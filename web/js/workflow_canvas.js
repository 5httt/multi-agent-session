'use strict';

import { api } from './api.js';
import { nodeActivity, observeWorkflow, paintWorkflowMotion } from './activity_motion.js';
import { bindStartRules } from './project_rules.js';
import { workflowTimeHtml } from './completion.js';
import { openNativePermissions } from './native_permissions.js';
import { bindRoundLimit, roundLimitField } from './round_limit.js';
import { escapeHtml, renderMarkdown } from './markdown.js';
import {
  $,
  DELIVERY_STATUS_META,
  RUN_STATUS_LABELS,
  WORKFLOW_MODE_LABELS,
  actorBadgeHtml,
  agentLabel,
  seatIdentity,
  hasNativePermissions,
  cleanStreamText,
  closeModal,
  openModal,
  state,
  toast,
  waitReasonHtml,
} from './state.js';

let hooks = {
  onOverviewChanged: () => {},
  onRefreshChat: async () => {},
  onJumpToMessage: () => {},
  onOpenAddSeat: () => {},
  onOpenEditAgent: () => {},
  onOpenFilePreview: () => {},
};

export const BUILTIN_OUTPUT_LABELS = {
  next: '下一步',
  completed: '完成后',
  consensus: '达成共识',
  round_limit: '达到讨论轮数',
  approved: '通过',
  rejected: '否决',
  changes_requested: '打回修改',
  stage_passed: '阶段通过',
  design_conflict: '方案分歧',
  needs_human: '等待人工',
};

const MODE_ACCENT = {
  single: 'var(--gpt)',
  worktree: 'var(--cyan)',
  round_robin: 'var(--gemini)',
  review_panel: 'var(--claude)',
  human: 'var(--violet)',
};

const STEP_W = 216;
const STEP_H = 92;
const TERM_SIZE = 52;
const COL_GAP = 152;
const ROW_GAP = 72;

const wf = {
  chatId: null,
  modules: [],
  modulesById: new Map(),
  workflows: [], // GET /api/workflows summary list
  activeTemplateMeta: null, // cached { id, revision, name, builtin, scope, project_id }
  draftRevision: 0,
  draftGraph: { name: '未命名工作流', viewport: { x: 40, y: 40, zoom: 1 }, nodes: [], edges: [] },
  dirty: false,
  editSerial: 0,
  validationSerial: 0,
  conflictMsg: '',
  applyNotice: '',
  validation: null,
  validationStale: true,
  runs: [],
  selectedRunId: null,
  runState: null,
  overviewRun: null,
  savedGraph: null,
  canvasMode: 'draft', // 'draft' | 'run'
  selection: null, // { type: 'node' | 'edge', id }
  leftCollapsed: false,
  runDockCollapsed: false,
  scopedModsOpen: false,
  advancedOpen: false,
  expandedSeats: new Set(), // `${nodeId}:${seatId}` kept open across live validations
  interacting: false,
  floatingMenu: null, // { kind: 'outcome' | 'spawn', x, y, worldX, worldY, source, sourceHandle, target?, targetHandle?, outcomes? }
  loading: false,
  loadSerial: 0,
  refreshSerial: 0,
  startRetry: null,
  actionRetries: new Map(),
  actionNote: null,
  applyingDraft: null,
  busyAction: false,
  creatingNew: false,
};

function copyPathText(text, label = '已复制路径') {
  if (!text) return;
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(String(text)).then(
      () => toast(label),
      () => toast('复制失败，请手动选中复制'),
    );
  }
}

let keyHandlerBound = false;
export function initWorkflowCanvas(callbacks = {}) {
  hooks = { ...hooks, ...callbacks };
  if (!keyHandlerBound && typeof window !== 'undefined' && typeof document !== 'undefined') {
    keyHandlerBound = true;
    window.addEventListener('keydown', (e) => {
      if (state.workspaceMode !== 'workflow' || wf.canvasMode !== 'draft') return;
      if (!$('modal-backdrop')?.hidden) return;
      const tag = document.activeElement?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || document.activeElement?.isContentEditable) return;
      if (e.key === 'Escape' && (wf.floatingMenu || wf.selection)) {
        wf.floatingMenu = null;
        wf.selection = null;
        renderWorkflowWorkspace();
        return;
      }
      if ((e.key === 'Delete' || e.key === 'Backspace') && wf.selection) {
        e.preventDefault();
        if (wf.selection.type === 'node') {
          const nid = wf.selection.id;
          wf.draftGraph.nodes = wf.draftGraph.nodes.filter((n) => n.id !== nid);
          wf.draftGraph.edges = wf.draftGraph.edges.filter((ed) => ed.source !== nid && ed.target !== nid);
          for (const n of wf.draftGraph.nodes) {
            if (Array.isArray(n.inputs)) n.inputs = n.inputs.filter((x) => x !== nid);
          }
        } else if (wf.selection.type === 'edge') {
          wf.draftGraph.edges = wf.draftGraph.edges.filter((ed) => ed.id !== wf.selection.id);
        }
        wf.selection = null;
        wf.floatingMenu = null;
        markDraftDirty();
        renderWorkflowWorkspace();
      }
    });
  }
}

export function getActiveWorkflowRun() {
  // The list has no entries to determine whether the live seat can resume while inspecting history.
  const active = r => ['running', 'waiting_human', 'stopping'].includes(r?.status);
  return [wf.runState, wf.overviewRun].find(active) || wf.runs.find(active) || null;
}

function waitingTone(reason) {
  return reason?.severity === 'error' ? 'err' : reason?.severity === 'info' ? 'blue' : 'warn';
}

export function updateWorkflowModeBadge() {
  const badge = $('workflow-mode-badge');
  if (!badge) return;
  if (!state.activeChatId) {
    badge.hidden = true;
    return;
  }
  const run = getActiveWorkflowRun();
  const status = run?.status || state.stageActions?.workflow_status;
  badge.title = '';
  if (['running', 'waiting_human', 'stopping'].includes(status) ||
      (!status && (state.chatData?.chat?.phase === 'workflow' || state.stageActions?.phase === 'workflow'))) {
    badge.hidden = false;
    if (status === 'waiting_human') {
      const reason = run?.wait_reason || state.stageActions?.wait_reason;
      badge.className = reason?.severity === 'error' ? 'ws-mode-badge err' : 'ws-mode-badge warn';
      badge.textContent = reason?.label || '待人工';
      badge.title = [reason?.message, reason?.action].filter(Boolean).join(' ');
    } else if (status === 'stopping') {
      badge.className = 'ws-mode-badge warn';
      badge.textContent = '停止中';
    } else {
      badge.className = 'ws-mode-badge running';
      badge.textContent = '运行中';
    }
    return;
  }
  badge.hidden = true;
}

// ==================== PURE GRAPH & LAYOUT HELPERS (EXPORTED FOR TESTS) ====================
function parseListInput(raw) {
  return String(raw || '')
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function uniqueId(prefix, existingIds) {
  const clean = String(prefix || 'item').replace(/[^\w.-]/g, '_').slice(0, 48) || 'item';
  const set = new Set(existingIds);
  if (!set.has(clean)) return clean;
  for (let i = 2; i < 999; i++) {
    const cand = `${clean}_${i}`;
    if (!set.has(cand)) return cand;
  }
  return `${clean}_${Date.now().toString(36)}`;
}

function stripCtrl(str, maxLen) {
  return String(str || '')
    .replace(/[\x00-\x1f\x7f]/g, ' ')
    .trim()
    .slice(0, maxLen);
}

export function cleanSeatPermissionsObj(rawPerm) {
  if (!rawPerm || typeof rawPerm !== 'object' || Array.isArray(rawPerm)) return null;
  const out = {};
  if (Object.prototype.hasOwnProperty.call(rawPerm, 'read') && Array.isArray(rawPerm.read)) {
    out.read = rawPerm.read.map((x) => String(x || '').trim()).filter(Boolean);
  }
  if (Object.prototype.hasOwnProperty.call(rawPerm, 'write') && Array.isArray(rawPerm.write)) {
    out.write = rawPerm.write.map((x) => String(x || '').trim()).filter(Boolean);
  }
  if (typeof rawPerm.terminal === 'boolean') {
    out.terminal = rawPerm.terminal;
  }
  return Object.keys(out).length ? out : null;
}

export function cleanAgentOverridesMap(rawOverrides, allowedAgents = null) {
  if (!rawOverrides || typeof rawOverrides !== 'object' || Array.isArray(rawOverrides)) return {};
  const allowed = Array.isArray(allowedAgents) ? new Set(allowedAgents) : null;
  const out = {};
  for (const [sid, rawOv] of Object.entries(rawOverrides)) {
    if (allowed && !allowed.has(sid)) continue;
    if (!rawOv || typeof rawOv !== 'object' || Array.isArray(rawOv)) continue;
    const item = {};
    if (typeof rawOv.role_card === 'string' && rawOv.role_card.trim()) {
      item.role_card = rawOv.role_card;
    }
    if (typeof rawOv.task === 'string' && rawOv.task.trim()) {
      item.task = rawOv.task.slice(0, 32000);
    }
    const perm = cleanSeatPermissionsObj(rawOv.permissions);
    if (perm) item.permissions = perm;
    if (Object.keys(item).length) out[sid] = item;
  }
  return out;
}

export function pruneSeatOverrides(rawNode, modulesById) {
  if (!rawNode || typeof rawNode !== 'object') return rawNode;
  const mod = rawNode.module ? modulesById?.get(rawNode.module) : null;
  const agents = rawNode.agents ?? mod?.agents ?? [];
  if (!Object.prototype.hasOwnProperty.call(rawNode, 'agent_overrides')) return rawNode;
  const cleaned = cleanAgentOverridesMap(rawNode.agent_overrides, agents);
  if (Object.keys(cleaned).length) {
    rawNode.agent_overrides = cleaned;
  } else if (mod?.agent_overrides && Object.keys(mod.agent_overrides).length) {
    rawNode.agent_overrides = {};
  } else {
    delete rawNode.agent_overrides;
  }
  return rawNode;
}

export function ensureEditableSeatOverrides(rawNode, modulesById) {
  if (!Object.prototype.hasOwnProperty.call(rawNode, 'agent_overrides') || !rawNode.agent_overrides || typeof rawNode.agent_overrides !== 'object') {
    const mod = rawNode.module ? modulesById?.get(rawNode.module) : null;
    const agents = rawNode.agents ?? mod?.agents ?? [];
    const inherited = mod?.agent_overrides ? cleanAgentOverridesMap(structuredClone(mod.agent_overrides), agents) : {};
    rawNode.agent_overrides = inherited;
  }
  return rawNode.agent_overrides;
}

const ROUTE_POLICIES = {
  reviewer: '审查人选线', manual: '由我选择', auto: '成员选线（旧版）',
  designated: '指定执行席位', consensus: '全员一致', majority: '多数票',
};

const EXECUTION_MODES = {single: '顺序接力', worktree: '并行实现'};

function modeLabel(node) {
  return node.mode === 'single' && node.agents.length > 1
    ? EXECUTION_MODES.single : WORKFLOW_MODE_LABELS[node.mode] || node.mode;
}

function policyOptions(mode) {
  return mode === 'human' ? ['manual'] : Object.keys(ROUTE_POLICIES);
}

function requiredOutputs(node) {
  switch (node.mode) {
    case 'worktree': return ['completed'];
    case 'round_robin': return node.max_rounds != null ? ['consensus', 'round_limit'] : ['consensus'];
    case 'review_panel': return ['approved', 'changes_requested'];
    default: return [];
  }
}

function outputEdges(graph, source, outcome) {
  return (graph?.edges || []).filter(e => e.source === source && (e.outcome || 'completed') === outcome);
}

export function addWorkflowOutput(raw, modules, name, condition = '') {
  const node = resolveDisplayNode(raw, modules);
  const label = stripCtrl(name, 40);
  if (node.kind !== 'step' || !label) throw new Error('请输入出口名称');
  if (Object.values(node.output_labels).includes(label)) throw new Error('此步骤已有同名出口');
  const out = uniqueId('branch', node.outputs);
  raw.outputs = [...node.outputs, out];
  raw.output_labels = { ...node.output_labels, [out]: label };
  const when = stripCtrl(condition, 500);
  if (when) raw.output_conditions = { ...node.output_conditions, [out]: when };
  return out;
}

export function removeWorkflowOutput(graph, raw, modules, out) {
  const node = resolveDisplayNode(raw, modules);
  if (node.outputs.length <= 1 || requiredOutputs(node).includes(out) || node.kind !== 'step') {
    throw new Error('此步骤需保留该出口');
  }
  raw.outputs = node.outputs.filter(o => o !== out);
  raw.output_labels = { ...node.output_labels };
  raw.output_conditions = { ...node.output_conditions };
  delete raw.output_labels[out];
  delete raw.output_conditions[out];
  raw.pause_outputs = node.pause_outputs.filter(o => o !== out);
  if (graph) {
    const removed = new Set(outputEdges(graph, raw.id, out));
    graph.edges = graph.edges.filter(e => !removed.has(e));
  }
}

export function connectWorkflowEdge(graph, options, modules) {
  const { sourceId, outcome, targetId, sourceHandle, targetHandle, replaceId } = options;
  const src = graph.nodes.find(n => n.id === sourceId);
  const dst = graph.nodes.find(n => n.id === targetId);
  if (!src || (targetId != null && (!dst || dst.kind === 'start'))) throw new Error('目标步骤无效');
  const node = resolveDisplayNode(src, modules);
  if (!node.outputs.includes(outcome)) throw new Error('请选择当前步骤的出口');
  const existing = replaceId && graph.edges.find(e => e.source === sourceId && e.id === replaceId);
  if (replaceId && !existing) throw new Error('原连线已不存在');
  const siblings = outputEdges(graph, sourceId, outcome).filter(e => e !== existing);
  if (siblings.some(e => e.target === targetId)) throw new Error('此出口已连接到该步骤');
  if (node.kind === 'start' && (siblings.length || targetId == null)) throw new Error('开始节点只能连接一个步骤');
  if (siblings.length && (targetId == null || siblings.some(e => e.target == null))) {
    throw new Error('同一出口不能同时连接到步骤和暂停，请改接原线');
  }
  const edge = existing || {id: uniqueId(`e_${sourceId}_${outcome}`, graph.edges.map(e => e.id)), source:sourceId};
  if (existing && edge.outcome !== outcome && edge.label === node.output_labels[edge.outcome]) delete edge.label;
  const retargeted = !existing || edge.target !== targetId;
  if (retargeted) delete edge.waypoints;
  edge.outcome = outcome;
  edge.target = targetId;
  if (sourceHandle) edge.source_handle = sourceHandle;
  if (targetHandle) edge.target_handle = targetHandle;
  if (retargeted) {
    if (wouldCreateCycle(graph, sourceId, targetId)) edge.loop = true;
    else {
      delete edge.loop;
      delete edge.max_loops;
    }
  }
  if (node.pause_outputs.includes(outcome)) src.pause_outputs = node.pause_outputs.filter(o => o !== outcome);
  if (!existing) graph.edges.push(edge);
  return edge;
}

// Keep custom outcomes and all their wires across mode or module changes.
function alignWorkflowOutputs(graph, raw, prev, next) {
  const outputs = [...next.outputs];
  const labels = {...next.output_labels};
  const conditions = {...next.output_conditions};
  const pauses = new Set(next.pause_outputs);
  const primary = outputs[0];
  const mapping = {
    completed:primary, consensus:primary, approved:primary,
    ...(next.mode === 'human' ? {changes_requested:'rejected'} : {}),
    ...(next.mode === 'review_panel' ? {rejected:'changes_requested'} : {}),
  };
  for (const old of prev.outputs) {
    const links = outputEdges(graph, raw.id, old);
    const mapped = mapping[old];
    let out = old;
    // Two independently created modules can both have an auto-generated "branch".
    if (outputs.includes(old) && !Object.hasOwn(BUILTIN_OUTPUT_LABELS, old) &&
        (next.output_labels[old] !== prev.output_labels[old] || next.output_conditions[old] !== prev.output_conditions[old])) {
      out = uniqueId('branch', [...outputs, ...prev.outputs]);
    } else if (!outputs.includes(old) && mapped && outputs.includes(mapped)) {
      const others = outputEdges(graph, raw.id, mapped);
      if (!links.some(e => others.some(o => o.target === e.target || e.target == null || o.target == null))) out = mapped;
    } else if (!outputs.includes(old) && !links.length && !prev.output_conditions[old] &&
        !prev.pause_outputs.includes(old) && ['rejected','changes_requested','round_limit'].includes(old)) continue;
    if (!outputs.includes(out)) outputs.push(out);
    labels[out] ||= prev.output_labels[old];
    if (prev.output_conditions[old]) conditions[out] ||= prev.output_conditions[old];
    if (prev.pause_outputs.includes(old)) pauses.add(out);
    for (const edge of links) {
      if (old !== out && edge.label === prev.output_labels[old]) delete edge.label;
      edge.outcome = out;
    }
  }
  raw.outputs = outputs;
  raw.output_labels = labels;
  raw.output_conditions = conditions;
  raw.pause_outputs = [...pauses].filter(out => !outputEdges(graph,raw.id,out).length);
}

function canSwitchExecutionMode(node, mode) {
  if (mode !== 'worktree' || node.mode !== 'single' || node.outputs.includes('completed')) return true;
  toast(`「${node.name}」缺少 completed 出口，未切换为并行实现`);
  return false;
}

export function syncNodeModeAndEdges(graph, raw, nextMode, modules) {
  if (!raw) return raw;
  const prev = resolveDisplayNode(raw, modules);
  if (!canSwitchExecutionMode(prev, nextMode)) return raw;
  raw.mode = nextMode;
  if (nextMode !== 'worktree') setMergeAgent(raw, null, modules);
  if (nextMode === 'human') {
    raw.agents = [];
    raw.agent_overrides = {};
  }
  if (nextMode === 'round_robin') raw.max_rounds = prev.max_rounds ?? null;
  if (!Object.hasOwn(EXECUTION_MODES, prev.mode) || !Object.hasOwn(EXECUTION_MODES, nextMode)) {
    const defaults = nextMode === 'human' ? ['approved','rejected'] : nextMode === 'single' ? ['completed'] :
      requiredOutputs({...prev, mode:nextMode});
    const outputs = nextMode === prev.mode ? [...new Set([...prev.outputs,...defaults])] : defaults;
    const next = resolveDisplayNode({ ...prev, mode:nextMode, outputs, pause_outputs:[] }, modules);
    alignWorkflowOutputs(graph, raw, prev, next);
  }
  if (!policyOptions(nextMode).includes(prev.route_policy)) {
    raw.route_policy = policyOptions(nextMode)[0];
    delete raw.route_agent;
  }
  return pruneSeatOverrides(raw, modules);
}

export function resolveDisplayNode(raw, modulesById) {
  const kind = raw.kind || 'step';
  if (kind === 'start') {
    return {
      ...raw,
      kind: 'start',
      mode: 'start',
      name: raw.name || '开始',
      outputs: ['next'],
      output_labels: { next: '下一步' },
      agents: [],
      pause_outputs: [],
      agent_overrides: {},
    };
  }
  if (kind === 'end') {
    return {
      ...raw,
      kind: 'end',
      mode: 'end',
      name: raw.name || '结束',
      outputs: [],
      output_labels: {},
      agents: [],
      pause_outputs: [],
      agent_overrides: {},
    };
  }
  const mod = raw.module ? modulesById?.get(raw.module) : null;
  const base = {
    name: mod?.name || raw.id,
    mode: 'single',
    agents: [],
    outputs: ['completed'],
    output_labels: {},
    pause_outputs: [],
    agent_overrides: {},
    prompt: '',
    default_task: '',
    inputs: [],
    message_refs: [],
    parameters: {},
  };
  const merged = mod ? { ...base, ...mod, ...raw } : { ...base, ...raw };
  merged.kind = 'step';
  merged.name = raw.name || mod?.name || raw.id;
  merged.agents = Array.isArray(merged.agents) ? merged.agents : [];
  merged.outputs = Array.isArray(merged.outputs) && merged.outputs.length ? merged.outputs : ['completed'];
  if (merged.mode === 'round_robin' && merged.max_rounds != null && !merged.outputs.includes('round_limit')) {
    merged.outputs = [...merged.outputs, 'round_limit'];
  }
  merged.pause_outputs = Array.isArray(merged.pause_outputs) ? merged.pause_outputs : [];
  const rawOverrides = Object.prototype.hasOwnProperty.call(raw, 'agent_overrides')
    ? raw.agent_overrides
    : mod?.agent_overrides || {};
  merged.agent_overrides = cleanAgentOverridesMap(rawOverrides, merged.agents);
  merged.task = raw.task !== undefined ? raw.task : mod?.default_task || '';
  const modLabels = mod?.output_labels && typeof mod.output_labels === 'object' ? mod.output_labels : {};
  const rawLabels = raw.output_labels && typeof raw.output_labels === 'object' ? raw.output_labels : {};
  const labels = {};
  for (const out of merged.outputs) {
    labels[out] = rawLabels[out] || modLabels[out] || BUILTIN_OUTPUT_LABELS[out] || out;
  }
  merged.output_labels = labels;
  merged.output_conditions = Object.fromEntries(Object.entries(merged.output_conditions || {})
    .filter(([out, value]) => merged.outputs.includes(out) && value));
  merged.route_policy = merged.mode === 'human' ? 'manual' : merged.route_policy || 'reviewer';
  if (merged.mode !== 'worktree' || (!Object.hasOwn(raw, 'merge_agent') && !merged.agents.includes(merged.merge_agent))) {
    delete merged.merge_agent;
  }
  if (!['designated','reviewer'].includes(merged.route_policy)) delete merged.route_agent;
  return merged;
}

export function resolveEdgeLabel(edge, srcDisplayNode) {
  if (edge.label && String(edge.label).trim()) return String(edge.label).trim();
  const out = edge.outcome || 'completed';
  return srcDisplayNode?.output_labels?.[out] || BUILTIN_OUTPUT_LABELS[out] || out;
}

function isLoopEdge(edge) {
  return edge.loop === true || edge.max_loops != null;
}

export function wouldCreateCycle(graph, sourceId, targetId) {
  if (!sourceId || !targetId) return false;
  if (sourceId === targetId) return true;
  // Adding sourceId -> targetId forms a cycle iff sourceId is reachable from targetId via non-loop edges
  const adj = new Map();
  for (const e of graph.edges || []) {
    if (!e.target || isLoopEdge(e)) continue;
    if (!adj.has(e.source)) adj.set(e.source, []);
    adj.get(e.source).push(e.target);
  }
  const seen = new Set([targetId]);
  const queue = [targetId];
  for (let cursor = 0; cursor < queue.length; cursor++) {
    const cur = queue[cursor];
    if (cur === sourceId) return true;
    for (const nxt of adj.get(cur) || []) {
      if (!seen.has(nxt)) {
        seen.add(nxt);
        queue.push(nxt);
      }
    }
  }
  return false;
}

export function autoLayoutGraph(graph, { clearWaypoints = false } = {}) {
  const nodes = graph.nodes || [];
  const edges = graph.edges || [];
  if (!nodes.length) return graph;

  const byId = new Map(nodes.map((n) => [n.id, n]));
  const adj = new Map(nodes.map((n) => [n.id, []]));
  for (const e of edges) {
    if (!e.target || isLoopEdge(e) || !byId.has(e.source) || !byId.has(e.target)) continue;
    adj.get(e.source).push(e.target);
  }

  // BFS topological column assignment from start node(s)
  const col = new Map();
  const starts = nodes.filter((n) => (n.kind || 'step') === 'start').map((n) => n.id);
  const roots = starts.length ? starts : [nodes[0].id];
  const queue = [];
  for (const r of roots) {
    col.set(r, 0);
    queue.push(r);
  }
  const visitedEdges = new Set();
  for (let cursor = 0; cursor < queue.length; cursor++) {
    const u = queue[cursor];
    const uCol = col.get(u);
    for (const v of adj.get(u) || []) {
      const ek = `${u}->${v}`;
      if (visitedEdges.has(ek)) continue;
      visitedEdges.add(ek);
      const nextCol = uCol + 1;
      if (!col.has(v) || (col.get(v) < nextCol && nextCol <= nodes.length)) {
        col.set(v, nextCol);
        queue.push(v);
      }
    }
  }

  // A step reached only via a return branch belongs below the main path.
  // Its exit goes back upstream and must not move that upstream column.
  const branches = new Set();
  for (const e of edges) {
    if (isLoopEdge(e) && col.has(e.source) && byId.has(e.target) && !col.has(e.target)) {
      branches.add(e.target);
      col.set(e.target, col.get(e.source) + 1);
    }
  }
  // Place any disconnected nodes neatly after existing columns
  let maxCol = Math.max(0, ...col.values());
  for (const n of nodes) {
    if (!col.has(n.id)) {
      maxCol += 1;
      col.set(n.id, maxCol);
    }
  }
  // Push end nodes to at least max column
  const finalCol = Math.max(1, ...col.values());
  for (const n of nodes) {
    if (n.kind === 'end' && col.get(n.id) < finalCol) {
      col.set(n.id, finalCol);
    }
  }

  const columns = new Map();
  for (const n of nodes) {
    const c = col.get(n.id);
    if (!columns.has(c)) columns.set(c, []);
    columns.get(c).push(n);
  }

  const sortedCols = [...columns.keys()].sort((a, b) => a - b);
  let curX = 56;
  const centerY = 200;
  for (const c of sortedCols) {
    const list = columns.get(c).sort((a,b) => Number(branches.has(a.id)) - Number(branches.has(b.id)));
    const colW = list.some((n) => (n.kind || 'step') === 'step') ? STEP_W : TERM_SIZE;
    const totalH =
      list.reduce((sum, n) => sum + ((n.kind || 'step') === 'step' ? STEP_H : TERM_SIZE), 0) +
      Math.max(0, list.length - 1) * ROW_GAP;
    let curY = Math.max(40, Math.round((centerY - totalH / 2) / 10) * 10);
    for (const n of list) {
      const isStep = (n.kind || 'step') === 'step';
      const nw = isStep ? STEP_W : TERM_SIZE;
      const nh = isStep ? STEP_H : TERM_SIZE;
      if (branches.has(n.id)) curY = Math.max(curY, centerY + 155);
      n.position = {
        x: Math.round((curX + (colW - nw) / 2) / 10) * 10,
        y: Math.max(40, Math.round(curY / 10) * 10),
      };
      curY += nh + ROW_GAP;
    }
    curX += colW + COL_GAP;
  }

  if (clearWaypoints) {
    for (const e of edges) {
      delete e.waypoints;
      const src = byId.get(e.source);
      const dst = e.target ? byId.get(e.target) : null;
      if (src && dst) {
        const returning = dst.position.x < src.position.x || isLoopEdge(e);
        const side = e.outcome === 'stage_passed' ? 'top' : 'bottom';
        e.source_handle = branches.has(src.id) ? 'left' : returning ? side : 'right';
        e.target_handle = returning ? side : 'left';
        if (branches.has(dst.id)) {
          e.source_handle = e.outcome === 'stage_passed' ? 'right' : 'bottom';
          e.target_handle = 'left';
        }
      }
    }
  }
  return graph;
}

export function buildStarterGraph(template = 'implement_review', participants = []) {
  const seatIds = (participants || []).map((p) => p.id);
  const s1 = seatIds.includes('gpt') ? 'gpt' : seatIds[0] || '';
  const s2 = seatIds.includes('claude') ? 'claude' : seatIds[1] || s1;
  const s3 = seatIds.includes('gemini') ? 'gemini' : seatIds[2] || s1;
  const uniq = (arr) => [...new Set(arr.filter(Boolean))];

  const g =
    template === 'discussion_implement' || template === 'full_cycle'
      ? {
          name: '讨论、实现与审查',
          viewport: { x: 36, y: 40, zoom: 0.92 },
          nodes: [
            { id: 'start', kind: 'start', name: '开始' },
            {
              id: 'discussion',
              module: 'discussion',
              name: '讨论方案',
              agents: uniq([s3, s2]),
              task: '围绕需求讨论方案边界、实现路径与验收标准',
            },
            { id: 'approval', module: 'approval', name: '人工确认' },
            {
              id: 'implement',
              module: 'implement',
              name: '代码实现',
              agents: uniq([s1]).slice(0, 1),
              inputs: ['discussion'],
              task: '依据确认方案完成实现并报告验证结果',
            },
            {
              id: 'review',
              module: 'review',
              name: '代码审查',
              agents: uniq([s2]),
              inputs: ['implement'],
            },
            { id: 'end', kind: 'end', name: '结束' },
          ],
          edges: [
            { id: 'e_start', source: 'start', outcome: 'next', target: 'discussion', source_handle: 'right', target_handle: 'left' },
            { id: 'e_disc_ok', source: 'discussion', outcome: 'consensus', target: 'approval', label: '达成共识', source_handle: 'right', target_handle: 'left' },
            { id: 'e_appr_ok', source: 'approval', outcome: 'approved', target: 'implement', label: '通过', source_handle: 'right', target_handle: 'left' },
            { id: 'e_appr_rej', source: 'approval', outcome: 'rejected', target: 'discussion', label: '退回重议', loop: true, source_handle: 'bottom', target_handle: 'bottom' },
            { id: 'e_impl_done', source: 'implement', outcome: 'completed', target: 'review', label: '完成后', source_handle: 'right', target_handle: 'left' },
            { id: 'e_rev_ok', source: 'review', outcome: 'approved', target: 'end', label: '通过', source_handle: 'right', target_handle: 'left' },
            { id: 'e_rev_fix', source: 'review', outcome: 'changes_requested', target: 'implement', label: '打回修改', loop: true, source_handle: 'bottom', target_handle: 'bottom' },
          ],
        }
      : {
          name: '实现与审查',
          viewport: { x: 40, y: 40, zoom: 1 },
          nodes: [
            { id: 'start', kind: 'start', name: '开始' },
            {
              id: 'implement',
              module: 'implement',
              name: '代码实现',
              agents: uniq([s1]).slice(0, 1),
              task: '依据需求完成代码实现，并报告验证结果',
            },
            {
              id: 'review',
              module: 'review',
              name: '代码审查',
              agents: uniq([s2]),
              inputs: ['implement'],
            },
            { id: 'end', kind: 'end', name: '结束' },
          ],
          edges: [
            { id: 's', source: 'start', outcome: 'next', target: 'implement', source_handle: 'right', target_handle: 'left' },
            { id: 'b', source: 'implement', outcome: 'completed', target: 'review', label: '完成后', source_handle: 'right', target_handle: 'left' },
            { id: 'ok', source: 'review', outcome: 'approved', target: 'end', label: '通过', source_handle: 'right', target_handle: 'left' },
            { id: 'rework', source: 'review', outcome: 'changes_requested', target: 'implement', label: '打回修改', loop: true, source_handle: 'bottom', target_handle: 'bottom' },
          ],
        };
  return autoLayoutGraph(g);
}

function nodeBoxMetrics(node) {
  const pos = node.position || { x: 0, y: 0 };
  const isStep = (node.kind || 'step') === 'step';
  const w = node.size?.w || (isStep ? STEP_W : TERM_SIZE);
  const h = node.size?.h || (isStep ? STEP_H : TERM_SIZE);
  return {
    x: pos.x,
    y: pos.y,
    w,
    h,
    cx: pos.x + w / 2,
    cy: pos.y + h / 2,
    handles: {
      top: { x: pos.x + w / 2, y: pos.y, nx: 0, ny: -1 },
      right: { x: pos.x + w, y: pos.y + h / 2, nx: 1, ny: 0 },
      bottom: { x: pos.x + w / 2, y: pos.y + h, nx: 0, ny: 1 },
      left: { x: pos.x, y: pos.y + h / 2, nx: -1, ny: 0 },
    },
  };
}

function chooseDefaultHandles(s, t, isLoop) {
  if (isLoop) return { sh: 'bottom', th: 'bottom' };
  const dx = t.cx - s.cx;
  const dy = t.cy - s.cy;
  if (Math.abs(dy) > Math.abs(dx) * 1.15) {
    return dy >= 0 ? { sh: 'bottom', th: 'top' } : { sh: 'top', th: 'bottom' };
  }
  return dx >= 0 ? { sh: 'right', th: 'left' } : { sh: 'left', th: 'right' };
}

// Keep arrowheads normal to their cards and labels on the longest straight segment.
function elbowPath(points, isLoop) {
  const first = points[0];
  let d = `M ${first.x} ${first.y}`, longest = -1, mx, my;
  for (let i = 1; i < points.length; i++) {
    const a = points[i-1], b = points[i], c = points[i+1];
    const length = Math.hypot(b.x-a.x,b.y-a.y);
    if (length > longest) {
      longest = length;
      mx = (a.x + b.x) / 2;
      my = (a.y + b.y) / 2;
    }
    if (!c || !length) {
      d += ` L ${b.x} ${b.y}`;
      continue;
    }
    const r = Math.min(14, length/2, Math.hypot(c.x-b.x,c.y-b.y)/2);
    d += ` L ${b.x+Math.sign(a.x-b.x)*r} ${b.y+Math.sign(a.y-b.y)*r}` +
         ` Q ${b.x} ${b.y} ${b.x+Math.sign(c.x-b.x)*r} ${b.y+Math.sign(c.y-b.y)*r}`;
  }
  return {d, mx, my, isLoop, isPause:false, points};
}

export function computeEdgeGeometry(srcNode, dstNode, edge, allEdges = [], loopIndex, ports = {}) {
  const s = nodeBoxMetrics(srcNode);

  if (!dstNode) {
    const sh = edge.source_handle || 'bottom';
    const p1 = ports.start || s.handles[sh] || s.handles.bottom;
    const x2 = p1.x + p1.nx * 74;
    const y2 = p1.y + p1.ny * 54;
    return {
      d: `M ${p1.x} ${p1.y} L ${x2} ${y2}`,
      mx: x2 + p1.nx * 28,
      my: y2,
      isLoop: false,
      isPause: true,
      points: [p1, { x: x2, y: y2 }],
    };
  }

  const t = nodeBoxMetrics(dstNode);
  const isLoop = isLoopEdge(edge) || srcNode.id === dstNode.id;
  const defaults = chooseDefaultHandles(s, t, isLoop);
  const sh = edge.source_handle || defaults.sh;
  const th = ports.th || edge.target_handle || defaults.th;
  const p1 = ports.start || s.handles[sh] || s.handles.right;
  const p2 = ports.end || t.handles[th] || t.handles.left;

  const wps = Array.isArray(edge.waypoints) ? edge.waypoints : [];
  if (wps.length > 0) {
    const pts = [p1, ...wps, p2];
    const d = pts.map((pt, i) => `${i === 0 ? 'M' : 'L'} ${Math.round(pt.x)} ${Math.round(pt.y)}`).join(' ');
    const midIdx = Math.floor((pts.length - 1) / 2);
    const a = pts[midIdx];
    const b = pts[midIdx + 1];
    return {
      d,
      mx: (a.x + b.x) / 2,
      my: (a.y + b.y) / 2,
      isLoop,
      isPause: false,
      points: pts,
    };
  }

  if (sh === th && (sh === 'bottom' || sh === 'top')) {
    const loopIdx = loopIndex ?? Math.max(0, allEdges.filter(e => isLoopEdge(e) && e.target != null).indexOf(edge));
    const dir = sh === 'top' ? -1 : 1;
    const baseY = dir > 0 ? Math.max(s.y + s.h, t.y + t.h) : Math.min(s.y, t.y);
    const y = baseY + dir * (54 + loopIdx * 34);
    if (p1.x !== p2.x) return elbowPath([p1, {x:p1.x,y}, {x:p2.x,y}, p2], isLoop);
  }

  const dx = p2.x-p1.x, dy = p2.y-p1.y;
  if (p1.nx*dx > 24 && -p2.ny*dy > 24) {
    return elbowPath([p1, {x:p2.x, y:p1.y}, p2], isLoop);
  }
  if (p1.ny*dy > 24 && -p2.nx*dx > 24) {
    return elbowPath([p1, {x:p1.x, y:p2.y}, p2], isLoop);
  }
  if (p1.nx*dx > 90 && p2.nx === -p1.nx && Math.abs(dy) > 110 && Math.abs(dy) > Math.abs(dx)/2) {
    const x = (p1.x+p2.x)/2;
    return elbowPath([p1, {x,y:p1.y}, {x,y:p2.y}, p2], isLoop);
  }

  // Smooth Feishu-style cubic Bezier aligned with anchor normals (separating parallel edges cleanly)
  const parallel = allEdges.filter(
    (e) =>
      e.source === edge.source &&
      e.target === edge.target &&
      !e.waypoints?.length &&
      (e.source_handle || defaults.sh) === sh &&
      (e.target_handle || defaults.th) === th,
  );
  const pIdx = parallel.indexOf(edge);
  const dist = Math.hypot(p2.x - p1.x, p2.y - p1.y);
  const spacing = Math.abs(p2.y - p1.y) > Math.abs(p2.x - p1.x) ? 152 : 68;
  const spread = parallel.length > 1 && pIdx >= 0 ? (pIdx - (parallel.length - 1) / 2) * spacing : 0;
  const pull = Math.min(140, Math.max(46, dist * 0.42));
  const perpX = dist > 1 ? -(p2.y - p1.y) / dist : 0;
  const perpY = dist > 1 ? (p2.x - p1.x) / dist : 1;
  const c1x = p1.x + p1.nx * pull + perpX * spread;
  const c1y = p1.y + p1.ny * pull + perpY * spread;
  const c2x = p2.x + p2.nx * pull + perpX * spread;
  const c2y = p2.y + p2.ny * pull + perpY * spread;
  const d = `M ${p1.x} ${p1.y} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${p2.x} ${p2.y}`;
  // For S-curves (bottom->top or top->bottom across horizontal span), place pill at t=0.28 so it stays clear of center horizontal wires
  const isCrossS = ((sh === 'bottom' && th === 'top') || (sh === 'top' && th === 'bottom')) && Math.abs(p2.x - p1.x) > 40;
  const u = isCrossS ? 0.28 : 0.5;
  const omt = 1 - u;
  const mx = omt * omt * omt * p1.x + 3 * omt * omt * u * c1x + 3 * omt * u * u * c2x + u * u * u * p2.x;
  const my = omt * omt * omt * p1.y + 3 * omt * omt * u * c1y + 3 * omt * u * u * c2y + u * u * u * p2.y;
  return { d, mx, my, isLoop, isPause: false, points: [p1, p2] };
}

// Spread shared ports in visual order. Waypoints and the underlying routing
// graph are left untouched, including when displaying an older run.
export function edgeLayout(nodes, edges) {
  const byId = new Map(nodes.map(n => [n.id, n]));
  const pairs = new Map(), geometry = new Map(), ports = new Map(), sides = new Map();
  const pair = e => e.source + '>' + e.target;
  for (const edge of edges) {
    const key = pair(edge);
    if (!pairs.has(key)) pairs.set(key, []);
    pairs.get(key).push(edge);
  }
  function attach(node, side, other, slot, key) {
    const box = nodeBoxMetrics(node);
    const anchor = box.handles[side];
    if (!anchor || (node.kind && node.kind !== 'step')) return;
    const id = node.id + ':' + side;
    if (!sides.has(id)) sides.set(id, []);
    const order = !other ? Infinity : anchor.ny ? other.cx : other.cy;
    sides.get(id).push({anchor,box,order,slot,key});
  }
  for (const edge of edges) {
    if (edge.waypoints?.length) continue;
    const src = byId.get(edge.source), dst = byId.get(edge.target);
    if (!src) continue;
    const s = nodeBoxMetrics(src), t = dst && nodeBoxMetrics(dst);
    const defaults = t ? chooseDefaultHandles(s,t,isLoopEdge(edge)) : {sh:'bottom'};
    const sh = edge.source_handle || defaults.sh;
    let th = edge.target_handle || defaults.th;
    // Two returns to a lower branch used to wrap under its outgoing wire.
    // Approach the near side instead of crossing the wire back to the main row.
    if (t && sh === 'bottom' && th === 'bottom' && t.y > s.y+s.h+64 && t.x > s.x+s.w+64 &&
        pairs.get(pair(edge)).some(e => e.source_handle === 'right' && e.target_handle === 'left')) th = 'left';
    const slot = {sh,th};
    ports.set(edge,slot);
    attach(src,sh,t,slot,'start');
    if (dst) attach(dst,th,s,slot,'end');
  }
  for (const group of sides.values()) {
    const {anchor,box} = group[0];
    const step = Math.min(anchor.ny ? 64 : 26, Math.max(0,(anchor.ny ? box.w : box.h)-24)/Math.max(1,group.length-1));
    group.sort((a,b) => {
      if (anchor.ny && Number.isFinite(a.order+b.order) &&
          (a.order-box.cx)*(b.order-box.cx) > 0) return b.order-a.order;
      return a.order-b.order || (a.key === 'start')-(b.key === 'start') ||
        (a.slot.sh === 'bottom')-(b.slot.sh === 'bottom');
    });
    group.forEach(({slot,key},i) => {
      const offset = (i-(group.length-1)/2)*step;
      slot[key] = {...anchor, x:anchor.x+Math.abs(anchor.ny)*offset, y:anchor.y+Math.abs(anchor.nx)*offset};
    });
  }
  const lanes = {top:[], bottom:[]};
  for (const edge of edges) {
    const src = byId.get(edge.source);
    if (!src) continue;
    const slot = ports.get(edge);
    let lane = 0;
    if (slot?.start && slot.end && slot.sh === slot.th && lanes[slot.sh]) {
      const x1 = Math.min(slot.start.x,slot.end.x), x2 = Math.max(slot.start.x,slot.end.x);
      const tracks = lanes[slot.sh];
      while (tracks[lane]?.some(range => x1 < range[1] && x2 > range[0])) lane++;
      (tracks[lane] ||= []).push([x1,x2]);
    }
    geometry.set(edge, computeEdgeGeometry(src, byId.get(edge.target), edge, pairs.get(pair(edge)), lane, slot));
  }
  return {byId, geometry};
}

function graphBounds(nodes, {byId, geometry}) {
  const points = nodes.flatMap(n => {
    const {x,y,w,h} = nodeBoxMetrics(n);
    return [{x,y}, {x:x+w, y:y+h}];
  });
  for (const [edge, geom] of geometry) {
    const labelWidth = 12 * (resolveEdgeLabel(edge, byId.get(edge.source)).length + 5);
    points.push(...geom.points, {x:geom.mx - labelWidth/2, y:geom.my - 16}, {x:geom.mx + labelWidth/2, y:geom.my + 16});
  }
  const xs = points.map(p => p.x), ys = points.map(p => p.y);
  return {minX: Math.min(...xs), minY: Math.min(...ys), maxX: Math.max(...xs), maxY: Math.max(...ys)};
}

function normalizeGraph(raw) {
  const g = raw && typeof raw === 'object' ? raw : {};
  const vp = g.viewport && typeof g.viewport === 'object' ? g.viewport : { x: 40, y: 40, zoom: 1 };
  const out = {
    name: typeof g.name === 'string' && g.name.trim() ? stripCtrl(g.name, 80) : '未命名工作流',
    viewport: {
      x: Number.isFinite(vp.x) ? vp.x : 40,
      y: Number.isFinite(vp.y) ? vp.y : 40,
      zoom: Number.isFinite(vp.zoom) && vp.zoom > 0 ? Math.min(1.8, Math.max(0.45, vp.zoom)) : 1,
    },
    nodes: Array.isArray(g.nodes) ? structuredClone(g.nodes) : [],
    edges: Array.isArray(g.edges) ? structuredClone(g.edges) : [],
  };
  if (typeof g.source_workflow_id === 'string' && /^[\w.-]{1,80}$/.test(g.source_workflow_id)) {
    out.source_workflow_id = g.source_workflow_id;
  }
  if (out.nodes.length && out.nodes.some((n) => !n.position || !Number.isFinite(n.position.x) || !Number.isFinite(n.position.y))) {
    autoLayoutGraph(out);
  }
  return out;
}

export function sanitizeGraphForApi(raw) {
  const g = normalizeGraph(raw);
  const out = {
    name: stripCtrl(g.name || '未命名工作流', 80) || '未命名工作流',
    viewport: {
      x: Math.round(g.viewport.x),
      y: Math.round(g.viewport.y),
      zoom: Math.round(g.viewport.zoom * 1000) / 1000,
    },
    nodes: g.nodes.map((n) => {
      const node = structuredClone(n);
      if (node.name != null) {
        const clean = stripCtrl(node.name, 60);
        if (clean) node.name = clean;
        else delete node.name;
      }
      if (node.position) {
        node.position = {
          x: Math.round(Number(node.position.x) || 0),
          y: Math.round(Number(node.position.y) || 0),
        };
      }
      if (node.size) {
        const w = Number(node.size.w);
        const h = Number(node.size.h);
        if (Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0) {
          node.size = { w: Math.round(w), h: Math.round(h) };
        } else {
          delete node.size;
        }
      }
      if (node.output_labels && typeof node.output_labels === 'object') {
        const cleaned = {};
        for (const [k, v] of Object.entries(node.output_labels)) {
          const cv = stripCtrl(v, 40);
          if (cv) cleaned[k] = cv;
        }
        if (Object.keys(cleaned).length) node.output_labels = cleaned;
        else delete node.output_labels;
      }
      if (node.output_conditions) {
        node.output_conditions = Object.fromEntries(Object.entries(node.output_conditions)
          .map(([k,v]) => [k,stripCtrl(v,500)]).filter(([,v]) => v));
      }
      if (node.permissions && typeof node.permissions === 'object') {
        node.permissions = {
          read: Array.isArray(node.permissions.read)
            ? node.permissions.read.map((x) => String(x || '').trim()).filter(Boolean)
            : [],
          write: Array.isArray(node.permissions.write)
            ? node.permissions.write.map((x) => String(x || '').trim()).filter(Boolean)
            : [],
          terminal: Boolean(node.permissions.terminal),
        };
      }
      if (Object.prototype.hasOwnProperty.call(node, 'agent_overrides')) {
        const cleanedOv = cleanAgentOverridesMap(
          node.agent_overrides,
          Array.isArray(node.agents) ? node.agents : null,
        );
        if (Object.keys(cleanedOv).length) {
          node.agent_overrides = cleanedOv;
        } else if (node.module) {
          node.agent_overrides = {};
        } else {
          delete node.agent_overrides;
        }
      }
      return node;
    }),
    edges: g.edges.map((e) => {
      const edge = structuredClone(e);
      if (edge.condition != null) {
        edge.condition = stripCtrl(edge.condition,500);
        if (!edge.condition) delete edge.condition;
      }
      if (edge.label != null) {
        const clean = stripCtrl(edge.label, 40);
        if (clean) edge.label = clean;
        else delete edge.label;
      }
      for (const hKey of ['source_handle', 'target_handle']) {
        if (edge[hKey] && !['top', 'right', 'bottom', 'left'].includes(edge[hKey])) {
          delete edge[hKey];
        } else if (!edge[hKey]) {
          delete edge[hKey];
        }
      }
      if (Array.isArray(edge.waypoints)) {
        const pts = edge.waypoints
          .slice(0, 8)
          .filter((p) => p && Number.isFinite(Number(p.x)) && Number.isFinite(Number(p.y)))
          .map((p) => ({ x: Math.round(Number(p.x)), y: Math.round(Number(p.y)) }));
        if (pts.length) edge.waypoints = pts;
        else delete edge.waypoints;
      } else {
        delete edge.waypoints;
      }
      return edge;
    }),
  };
  if (g.source_workflow_id) out.source_workflow_id = g.source_workflow_id;
  return out;
}

export function buildModulePayloadFromNode(rawNode, modulesById, customName, { includeSeats = false } = {}) {
  const disp = resolveDisplayNode(rawNode, modulesById);
  const mode = disp.mode === 'start' || disp.mode === 'end' ? 'single' : disp.mode;
  const outputs = [...disp.outputs];
  const outputLabels = {};
  for (const out of outputs) {
    outputLabels[out] = stripCtrl(disp.output_labels?.[out] || BUILTIN_OUTPUT_LABELS[out] || out, 40) || out;
  }
  const savedAgents = includeSeats && mode !== 'human' ? [...disp.agents] : [];
  const body = {
    name: stripCtrl(customName || disp.name || '自定义步骤', 60) || '自定义步骤',
    mode,
    ...(mode === 'round_robin' ? { max_rounds: disp.max_rounds ?? null } : {}),
    agents: savedAgents,
    prompt: String(disp.prompt || ''),
    default_task: String(disp.task || ''),
    outputs,
    output_labels: outputLabels,
    output_conditions: { ...disp.output_conditions },
    route_policy: disp.route_policy === 'designated' && !includeSeats ? 'auto' : disp.route_policy,
    ...(includeSeats && disp.merge_agent ? {merge_agent:disp.merge_agent} : {}),
    ...(includeSeats && disp.route_agent && ['designated','reviewer'].includes(disp.route_policy) ? {route_agent:disp.route_agent} : {}),
    pause_outputs: (disp.pause_outputs || []).filter((o) => outputs.includes(o)),
  };
  if (includeSeats && savedAgents.length) {
    const cleanedOv = cleanAgentOverridesMap(disp.agent_overrides, savedAgents);
    if (Object.keys(cleanedOv).length) {
      body.agent_overrides = cleanedOv;
    }
  }
  if (rawNode.parameters && Object.keys(rawNode.parameters).length) {
    body.parameters = structuredClone(rawNode.parameters);
  }
  return body;
}

// ==================== DATA LOADING & SSE REFRESH ====================
// Keep only the editable draft in this tab. Run snapshots and their selections
// are reloaded from the server, never restored from the editor.
const pendingDrafts = new Map();
export function resetWorkflowForChat(cid) {
  if (wf.chatId === cid) return;
  if (wf.chatId && wf.dirty) {
    const { draftGraph, draftRevision, editSerial, conflictMsg, selection } = wf;
    pendingDrafts.set(wf.chatId, {
      draftGraph, draftRevision, editSerial, conflictMsg,
      selection: wf.canvasMode === 'draft' ? selection : null,
    });
  }
  const pending = pendingDrafts.get(cid);
  pendingDrafts.delete(cid);
  clearTimeout(validateTimer);
  clearTimeout(sseRefreshTimer);
  if ($('wf-merge-form')) closeModal();
  syncMergeClock(null);
  wf.chatId = cid;
  ++wf.loadSerial;
  ++wf.refreshSerial;
  ++wf.validationSerial;
  wf.loading = false;
  wf.creatingNew = false;
  wf.draftRevision = pending?.draftRevision ?? 0;
  wf.draftGraph = pending?.draftGraph ?? normalizeGraph(null);
  wf.editSerial = pending?.editSerial ?? 0;
  wf.workflows = [];
  wf.activeTemplateMeta = null;
  wf.dirty = Boolean(pending);
  wf.conflictMsg = pending?.conflictMsg ?? '';
  wf.applyNotice = '';
  wf.validation = null;
  wf.validationStale = true;
  wf.runs = [];
  wf.selectedRunId = null;
  wf.runView = null;
  wf.runState = null;
  wf.overviewRun = null;
  wf.savedGraph = null;
  wf.canvasMode = 'draft';
  wf.selection = pending?.selection ?? null;
  wf.floatingMenu = null;
  wf.expandedSeats.clear();
  wf.startRetry = null;
  wf.actionRetries.clear();
  wf.actionNote = null;
  wf.busyAction = false;
  wf.applyingDraft = null;
  updateWorkflowModeBadge();
  if (cid) void loadWorkflowForChat(cid, { quiet: state.workspaceMode !== 'workflow' });
}

async function refreshWorkflowAssets() {
  const pid = state.activeProjectId;
  const cid = wf.chatId;
  const [modRes, tplRes] = await Promise.all([
    api.listWorkflowModules().catch(() => ({ modules: [] })),
    api.listWorkflows(pid ? { project_id: pid } : {}).catch(() => ({ workflows: [] })),
  ]);
  if (wf.chatId !== cid || state.activeProjectId !== pid) return;
  wf.modules = modRes.modules || [];
  wf.modulesById = new Map(wf.modules.map((m) => [m.id, m]));
  wf.workflows = tplRes.workflows || [];
  if (wf.draftGraph.source_workflow_id) {
    wf.activeTemplateMeta = wf.workflows.find((w) => w.id === wf.draftGraph.source_workflow_id) || null;
  }
}

export async function loadWorkflowForChat(cid = state.activeChatId, { quiet = false, keepDraft = true } = {}) {
  if (!cid || cid !== state.activeChatId) return;
  const serial = ++wf.loadSerial;
  const { editSerial, refreshSerial, draftGraph } = wf;
  wf.loading = true;
  if (!quiet && state.workspaceMode === 'workflow') renderWorkflowWorkspace();
  try {
    const pid = state.activeProjectId;
    const [modRes, tplRes, draftRes, runsRes] = await Promise.all([
      api.listWorkflowModules().catch(() => ({ modules: [] })),
      api.listWorkflows(pid ? { project_id: pid } : {}).catch(() => ({ workflows: [] })),
      api.getWorkflowDraft(cid).catch(() => null),
      api.listWorkflowRuns(cid).catch(() => null),
    ]);
    if (serial !== wf.loadSerial || state.activeChatId !== cid) return;
    wf.modules = modRes.modules || [];
    wf.modulesById = new Map(wf.modules.map((m) => [m.id, m]));
    wf.workflows = tplRes.workflows || [];
    const revision = draftRes?.revision ?? 0;
    const discard = !keepDraft && draftGraph === wf.draftGraph && editSerial === wf.editSerial;
    if (!draftRes) {
      wf.conflictMsg = '本群流程读取失败，请重试';
    } else if (wf.dirty && !discard) {
      if (revision > wf.draftRevision) wf.conflictMsg = `已有新版 v${revision}，本地修改已保留`;
      if (revision === wf.draftRevision) {
        wf.savedGraph = draftRes.graph;
        wf.conflictMsg = '';
      }
    } else if (revision > wf.draftRevision || (revision === wf.draftRevision && (discard || !wf.savedGraph))) {
      wf.draftRevision = revision;
      wf.savedGraph = draftRes.graph;
      wf.draftGraph = normalizeGraph(draftRes.graph);
      wf.selection = null;
      wf.validation = null;
      wf.dirty = false;
      wf.conflictMsg = '';
      // Rebind visible controls to the replacement before the next async validation.
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace();
    } else if (revision === wf.draftRevision) {
      wf.conflictMsg = '';
    }
    wf.activeTemplateMeta = wf.draftGraph.source_workflow_id
      ? wf.workflows.find((w) => w.id === wf.draftGraph.source_workflow_id) || null
      : null;
    if (runsRes && refreshSerial === wf.refreshSerial) {
      wf.runs = runsRes.runs || [];
      const activeRun = wf.runs.find((r) => ['running', 'waiting_human', 'stopping'].includes(r.status));
      if (activeRun && !wf.selectedRunId && !wf.dirty) wf.canvasMode = 'run';
      if (wf.runs.length) {
        await refreshWorkflowRun(cid, wf.selectedRunId, { silent: true, summaries: wf.runs });
      } else {
        wf.selectedRunId = wf.runState = wf.overviewRun = null;
        wf.canvasMode = 'draft';
      }
    }
    if (serial !== wf.loadSerial || state.activeChatId !== cid) return;
    if (wf.draftGraph.nodes.length && wf.canvasMode === 'draft' && state.workspaceMode === 'workflow') {
      await validateDraft({ silent: true });
    }
  } finally {
    if (serial === wf.loadSerial) {
      wf.loading = false;
      hooks.onOverviewChanged();
      updateWorkflowModeBadge();
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: true });
    }
  }
}

export async function refreshWorkflowRun(cid = state.activeChatId, wid = wf.selectedRunId, { silent = false, summaries = null, fromPoll = false } = {}) {
  if (!cid || cid !== state.activeChatId) return;
  const serial = ++wf.refreshSerial;
  try {
    const runs = summaries || (await api.listWorkflowRuns(cid)).runs || [];
    if (state.activeChatId !== cid || serial !== wf.refreshSerial) return;
    wf.runs = runs;
    const current = runs.find(r => ['running', 'waiting_human', 'stopping'].includes(r.status)) || runs[0];
    const targetWid = runs.some(r => r.id === wid) ? wid : current?.id;
    if (targetWid) {
      wf.selectedRunId = targetWid;
      const [detail, overview] = await Promise.all([
        api.getWorkflowRun(cid, targetWid),
        current.id === targetWid ? null : api.getWorkflowRun(cid, current.id),
      ]);
      if (state.activeChatId !== cid || serial !== wf.refreshSerial || wf.selectedRunId !== targetWid) return;
      wf.runState = detail;
      observeWorkflow(wf.overviewRun, overview || detail);
      wf.overviewRun = overview || detail;
    } else {
      wf.runState = null;
      wf.overviewRun = null;
    }
    syncMergeClock(pendingMerge(wf.overviewRun));
    const openReview = $('wf-merge-form')?.dataset;
    if (openReview?.reviewState === 'reviewing' && !wf.busyAction) {
      const run = [wf.overviewRun, wf.runState].find(r => r?.id === Number(openReview.flowId));
      const review = run?.entries?.find(e => e.id === Number(openReview.flowEntry))?.merge_review;
      if (review && review.state !== 'reviewing') openWorkflowMergeReview({dataset:openReview});
    }
    hooks.onOverviewChanged();
    updateWorkflowModeBadge();
    if (!silent && state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll });
  } catch {
    /* Non-fatal refresh error. */
  }
}

let sseRefreshTimer = null;
export function onWorkflowSseEvent() {
  const cid = state.activeChatId;
  if (!cid) return;
  clearTimeout(sseRefreshTimer);
  sseRefreshTimer = setTimeout(() => {
    void refreshWorkflowRun(cid, wf.selectedRunId, { fromPoll: true });
  }, 180);
}

// ==================== DRAFT OPERATIONS & VALIDATION ====================
let validateTimer = null;
function scheduleQuietValidate() {
  clearTimeout(validateTimer);
  validateTimer = setTimeout(() => {
    if (state.workspaceMode === 'workflow' && wf.canvasMode === 'draft' && wf.draftGraph.nodes.length) {
      void validateDraft({ silent: true });
    }
  }, 360);
}

function startRunLabel(temporary) {
  return temporary ? '▶ 仅本次运行' : '▶ 运行';
}

function applyRunLabel(dirty) {
  return dirty ? '设为默认并应用' : '应用到本次运行';
}

function markDraftDirty({ validateSoon = true } = {}) {
  if (!wf.dirty) {
    const tag = $('workflow-workspace')?.querySelector('.wf-ver-tag');
    if (tag) tag.textContent = '当前修改 · 未设为默认';
    const start = $('workflow-workspace')?.querySelector('#wf-btn-start');
    if (start) start.textContent = startRunLabel(true);
    const apply = $('workflow-workspace')?.querySelector('#wf-btn-apply');
    if (apply) {
      apply.textContent = applyRunLabel(true);
      apply.disabled = Boolean(wf.conflictMsg || wf.busyAction || wf.applyingDraft);
    }
  }
  ++wf.editSerial;
  wf.dirty = true;
  wf.validationStale = true;
  wf.startRetry = null;
  if (validateSoon) scheduleQuietValidate();
}

async function validateDraft({ silent = false } = {}) {
  const cid = state.activeChatId;
  if (!cid) return null;
  const serial = ++wf.validationSerial;
  const { draftGraph, editSerial } = wf;
  const current = () => serial === wf.validationSerial && wf.draftGraph === draftGraph && wf.editSerial === editSerial;
  try {
    const clean = sanitizeGraphForApi(draftGraph);
    const res = await api.validateWorkflow(cid, { graph: clean });
    if (!current()) return null;
    wf.validation = res;
    wf.validationStale = false;
    if (!silent) {
      toast(
        res.valid
          ? res.warnings?.length
            ? `校验通过（含 ${res.warnings.length} 条校验提示）`
            : '工作流校验通过'
          : `发现 ${res.errors.length} 项待处理问题`,
      );
    }
    if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: silent });
    return res;
  } catch (err) {
    if (!silent && current()) toast('校验失败：' + err.message);
    return null;
  }
}

function showDraftConflict() {
  wf.conflictMsg = '本群流程已更新，可先另存到工作流库';
  toast(wf.conflictMsg);
  renderWorkflowWorkspace();
}

async function saveDraft({ silent = false } = {}) {
  const cid = state.activeChatId;
  if (!cid) return false;
  const { draftGraph, draftRevision, editSerial } = wf;
  try {
    const res = await api.saveWorkflowDraft(cid, {
      revision: draftRevision,
      graph: sanitizeGraphForApi(draftGraph),
    });
    // Acknowledgements belong to the submitted graph, even while another chat is open.
    const owner = wf.chatId === cid ? wf : pendingDrafts.get(cid);
    if (owner?.draftGraph !== draftGraph || owner.draftRevision !== draftRevision) return false;
    owner.draftRevision = res.revision;
    owner.conflictMsg = '';
    if (owner !== wf) {
      if (owner.editSerial === editSerial) pendingDrafts.delete(cid);
      return false;
    }
    wf.savedGraph = res.graph;
    if (!silent) void hooks.onRefreshChat();
    if (wf.editSerial !== editSerial) {
      toast('已保存，后续修改尚未保存');
      renderWorkflowWorkspace({ fromPoll: true });
      return false;
    }
    wf.dirty = false;
    renderWorkflowWorkspace({ fromPoll: true });
    const check = await validateDraft({ silent: true });
    if (!silent && wf.draftGraph === draftGraph && !wf.dirty && wf.draftRevision === res.revision) {
      const live = getActiveWorkflowRun();
      const hint = check && !check.valid ? '请修正画布中的错误后再启动' :
        lockedParallelStep(live) ? '当前块已创建并行工作树，接力设置供新运行使用' :
        live?.temporary ? '本次运行保留原设置，可在暂停时手动应用' :
        live?.status === 'running' || live?.status === 'stopping' ? '手动暂停后应用' :
        pendingMerge(live) ? '请先处理当前合并' : live ? '可应用到本次运行' : '全群新任务将使用此版本';
      toast(`已设为本群默认流程 v${res.revision}，${hint}`);
    }
    return wf.draftGraph === draftGraph && !wf.dirty;
  } catch (err) {
    if (wf.draftGraph !== draftGraph || wf.draftRevision !== draftRevision) return false;
    if (err.status === 409) {
      showDraftConflict();
    } else {
      toast('设置本群默认流程失败：' + err.message);
    }
    return false;
  }
}

async function applyDraftToPausedRun(run) {
  const cid = state.activeChatId;
  if (!cid || wf.chatId !== cid || !run || run.status !== 'waiting_human' ||
      wf.busyAction || wf.applyingDraft || wf.conflictMsg || pendingMerge(run)) return;
  const graph = wf.draftGraph;
  wf.applyingDraft = graph;
  try {
    if (wf.dirty && !await saveDraft({ silent: true })) return;
    if (state.activeChatId !== cid || wf.chatId !== cid || wf.draftGraph !== graph || wf.dirty ||
        wf.runState?.id !== run.id || wf.runState?.current_entry_id !== run.current_entry_id ||
        wf.runState?.revision !== run.revision || wf.runState?.status !== 'waiting_human') return;
    await submitWorkflowAction({
      action: 'apply_draft', revision: wf.draftRevision, run_revision: run.revision,
    }, run);
  } finally {
    if (wf.applyingDraft === graph) {
      wf.applyingDraft = null;
      renderWorkflowWorkspace({ fromPoll: true });
    }
  }
}

async function applySavedWorkflow(tplSummary) {
  const cid = state.activeChatId;
  if (!cid || !tplSummary) return;
  const { draftGraph, draftRevision, editSerial } = wf;
  try {
    const res = await api.applyWorkflowTemplate(cid, {
      workflow_id: tplSummary.id,
      revision: draftRevision,
      workflow_revision: tplSummary.revision,
    });
    if (draftGraph !== wf.draftGraph || draftRevision !== wf.draftRevision) return;
    if (editSerial !== wf.editSerial) return showDraftConflict();
    wf.draftRevision = res.revision;
    wf.savedGraph = res.graph;
    const nextGraph = normalizeGraph(res.graph);
    nextGraph.name = tplSummary.name || nextGraph.name;
    // Always cleanly layout if any node lacked coordinates
    const neededLayout = !res.graph?.nodes?.every((n) => n.position);
    if (neededLayout) {
      autoLayoutGraph(nextGraph, { clearWaypoints: true });
    }
    wf.draftGraph = nextGraph;
    wf.activeTemplateMeta = tplSummary;
    wf.dirty = neededLayout;
    wf.conflictMsg = '';
    wf.canvasMode = 'draft';
    wf.selection = null;
    wf.floatingMenu = null;
    wf.expandedSeats.clear();

    const hints = [];
    if (res.unbound_nodes?.length) hints.push(`${res.unbound_nodes.length} 个步骤待指定本群席位`);
    if (res.cleared_message_refs?.length) hints.push(`已清空 ${res.cleared_message_refs.length} 处旧消息引用`);
    wf.applyNotice = hints.length ? `已载入「${tplSummary.name}」：${hints.join('，')}` : '';
    closeModal();
    toast(wf.applyNotice || `已载入工作流「${tplSummary.name}」`);
    void hooks.onRefreshChat();
    await validateDraft({ silent: true });
    if (wf.draftGraph !== nextGraph || wf.editSerial !== editSerial) return;
    fitCanvasToGraph();
    renderWorkflowWorkspace();
  } catch (err) {
    if (wf.draftGraph !== draftGraph) return;
    if (err.status === 409) {
      showDraftConflict();
      await loadWorkflowForChat(cid);
    } else {
      toast('载入工作流失败：' + err.message);
    }
  }
}

function fitCanvasToGraph(graph = activeDisplayGraph().graph) {
  const stage = document.querySelector('#wf-stage');
  const nodes = graph.nodes || [];
  if (!nodes.length) return;
  const sw = stage?.clientWidth || 780;
  const sh = stage?.clientHeight || 420;
  const {minX, minY, maxX, maxY} = graphBounds(nodes, edgeLayout(nodes, graph.edges));
  const pad = 32;
  const gw = Math.max(200, maxX - minX + pad * 2);
  const gh = Math.max(160, maxY - minY + pad * 2);
  const zoom = Math.min(1.02, Math.max(0.45, Math.min(sw / gw, sh / gh)));
  const z = Math.floor(zoom * 100) / 100;
  const x = Math.round((sw - (maxX - minX) * z) / 2 - minX * z);
  const y = Math.round((sh - (maxY - minY) * z) / 2 - minY * z);
  graph.viewport = { x, y, zoom: z };
}

export function nextTempDraftName(workflows = []) {
  let maxN = 0;
  for (const w of workflows || []) {
    const m = /^临时草稿[（(](\d+)[）)]$/.exec(String(w?.name || '').trim());
    if (m) maxN = Math.max(maxN, Number(m[1]));
  }
  return `临时草稿（${maxN + 1}）`;
}

async function createNewWorkflow() {
  const cid = state.activeChatId;
  if (!cid || wf.creatingNew) return;
  const { draftGraph, draftRevision, editSerial } = wf;
  const creating = wf.creatingNew = Symbol();
  const current = () => wf.creatingNew === creating && wf.draftGraph === draftGraph && wf.draftRevision === draftRevision;
  try {
    let savedTempName = '';
    const hasContent = (wf.draftGraph.nodes || []).length > 0 || (wf.draftGraph.edges || []).length > 0;
    if (hasContent) {
      const allRes = await api.listWorkflows().catch(() => ({ workflows: wf.workflows }));
      if (!current() || editSerial !== wf.editSerial) return;
      savedTempName = nextTempDraftName(allRes.workflows || wf.workflows);
      const cleanCur = sanitizeGraphForApi(wf.draftGraph);
      cleanCur.name = savedTempName;
      delete cleanCur.source_workflow_id;
      await api.createWorkflowTemplate({
        name: savedTempName,
        description: '新建工作流时自动保存的临时草稿',
        scope: 'global',
        project_id: null,
        graph: cleanCur,
      });
      if (!current() || editSerial !== wf.editSerial) return;
    }

    const freshGraph = {
      name: '新工作流',
      viewport: { x: 40, y: 40, zoom: 1 },
      nodes: [
        { id: 'start', kind: 'start', name: '开始', position: { x: 160, y: 180 } },
        { id: 'end', kind: 'end', name: '结束', position: { x: 600, y: 180 } },
      ],
      edges: [],
    };
    const draftRes = await api.saveWorkflowDraft(cid, {
      revision: draftRevision,
      graph: sanitizeGraphForApi(freshGraph),
    });
    if (!current()) return;
    if (editSerial !== wf.editSerial) return showDraftConflict();
    wf.draftRevision = draftRes.revision;
    wf.savedGraph = draftRes.graph;
    void hooks.onRefreshChat();
    wf.draftGraph = normalizeGraph(draftRes.graph);
    wf.activeTemplateMeta = null;
    wf.dirty = false;
    wf.conflictMsg = '';
    wf.applyNotice = '';
    wf.canvasMode = 'draft';
    wf.selection = null;
    wf.floatingMenu = null;
    wf.expandedSeats.clear();
    const nextGraph = wf.draftGraph;
    if ($('wf-lib-new')) closeModal();
    fitCanvasToGraph();
    renderWorkflowWorkspace();
    await refreshWorkflowAssets();
    if (wf.draftGraph !== nextGraph) return;
    await validateDraft({ silent: true });
    if (wf.draftGraph !== nextGraph) return;
    toast(savedTempName ? `已将原画布自动保存为「${savedTempName}」，并新建工作流` : '已新建空白工作流');
  } catch (err) {
    if (wf.creatingNew !== creating) return;
    if (err.status === 409 && current()) return showDraftConflict();
    toast('新建工作流失败：' + err.message);
  } finally {
    if (wf.creatingNew === creating) wf.creatingNew = false;
  }
}

// ==================== MODALS: WORKFLOW LIBRARY, SAVE WORKFLOW, MODULE MANAGER, POLICY, START ====================
function openWorkflowLibraryModal() {
  const projId = state.activeProjectId;
  const projNameById = new Map(state.projects.map((p) => [p.id, p.name]));
  let scopeFilter = 'all';
  let category = '', search = '';
  const categories = [...new Set(wf.workflows.map(w => w.category).filter(Boolean))];

  const renderBody = () => {
    const list = wf.workflows.filter((w) => {
      if (category && w.category !== category) return false;
      if (search && ![w.name,w.description,w.category].join(' ').toLowerCase().includes(search)) return false;
      if (scopeFilter === 'global') return w.scope === 'global';
      if (scopeFilter === 'project') return w.scope === 'project';
      return true;
    });
    if (!list.length) {
      if (search || category) return '<div class="ins-empty">没找到匹配的工作流，试试其他关键词或分类。</div>';
      return `<div class="ins-empty">工作流库为空。编辑后点击「存入工作流库」，其他群聊也能复用。</div>`;
    }
    return list
      .map((w) => {
        const isCurrent = wf.draftGraph.source_workflow_id === w.id;
        const scopeTag = w.builtin
          ? `<span class="pill proposal">系统推荐${w.category ? " · " + escapeHtml(w.category) : ""}</span>`
          : w.scope === 'project'
            ? `<span class="pill">项目 · ${escapeHtml(projNameById.get(w.project_id) || '当前项目')}</span>`
            : '<span class="pill stance-agree">全局复用</span>';
        return `<div class="wf-lib-card${isCurrent ? ' is-current' : ''}">
          <div class="wf-lib-card-main">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <strong>${escapeHtml(w.name)}</strong>
              ${scopeTag}
              <span class="mono" style="font-size:11px;color:var(--text-muted)">${w.node_count} 节点 · v${w.revision}</span>
            </div>
            ${w.description ? `<div class="card-actor-role">${escapeHtml(w.description)}</div>` : ''}
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-shrink:0">
            <button type="button" class="btn btn-primary btn-xs" data-lib-apply="${escapeHtml(w.id)}">载入当前群</button>
            <button type="button" class="btn btn-ghost btn-xs" data-lib-clone="${escapeHtml(w.id)}">另存副本</button>
            ${
              !w.builtin
                ? `<button type="button" class="btn btn-ghost btn-xs" style="color:var(--err)" data-lib-del="${escapeHtml(w.id)}">删除</button>`
                : ''
            }
          </div>
        </div>`;
      })
      .join('');
  };

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">工作流库</h2>
        <p class="modal-sub">载入后更新本群默认流程，正在运行的任务保持原样。</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <div class="modal-body">
      <div class="ins-row">
        <div class="segmented">
          <button type="button" class="seg-btn active" data-lib-scope="all">全部 (${wf.workflows.length})</button>
          <button type="button" class="seg-btn" data-lib-scope="global">全局</button>
          <button type="button" class="seg-btn" data-lib-scope="project">本项目</button>
        </div>
        <div style="display:flex;gap:6px;align-items:center">
          <button type="button" class="btn btn-primary btn-xs" id="wf-lib-new">＋ 新建工作流</button>
          <button type="button" class="btn btn-secondary btn-xs" id="wf-lib-save-cur">将当前画布保存入库</button>
        </div>
      </div>
      <div class="wf-lib-filters">
        <input type="search" class="input" id="wf-lib-search" aria-label="搜索工作流" placeholder="搜索工作流，例如辩论、改代码、论文、资料">
        <select class="select" id="wf-lib-category" aria-label="工作流分类">
          <option value="">全部分类</option>
          ${categories.map(c=>`<option>${escapeHtml(c)}</option>`).join('')}
        </select>
      </div>
      <div id="wf-lib-list" class="wf-lib-list">${renderBody()}</div>
    </div>
    `,
    (dialog) => {
      const listEl = dialog.querySelector('#wf-lib-list');
      const bindRows = () => {
        listEl.querySelectorAll('[data-lib-apply]').forEach((b) => {
          b.onclick = () => {
            const item = wf.workflows.find((x) => x.id === b.dataset.libApply);
            if (item) void applySavedWorkflow(item);
          };
        });
        listEl.querySelectorAll('[data-lib-clone]').forEach((b) => {
          b.onclick = async () => {
            try {
              const full = await api.getWorkflowTemplate(b.dataset.libClone);
              if (!listEl.isConnected) return;
              openSaveWorkflowModal({
                forceNew: true,
                initialName: `${full.name}（副本）`,
                initialDesc: full.description || '',
                graphOverride: full.graph,
              });
            } catch (err) {
              toast('读取工作流失败：' + err.message);
            }
          };
        });
        listEl.querySelectorAll('[data-lib-del]').forEach((b) => {
          b.onclick = async () => {
            const item = wf.workflows.find((x) => x.id === b.dataset.libDel);
            if (!item) return;
            b.disabled = true;
            try {
              await api.deleteWorkflowTemplate(item.id);
              if (!listEl.isConnected) return;
              if (wf.draftGraph.source_workflow_id === item.id) {
                delete wf.draftGraph.source_workflow_id;
                wf.activeTemplateMeta = null;
              }
              await refreshWorkflowAssets();
              listEl.innerHTML = renderBody();
              bindRows();
              toast(`已删除工作流「${item.name}」`);
              renderWorkflowWorkspace();
            } catch (err) {
              toast('删除失败：' + err.message);
              b.disabled = false;
            }
          };
        });
      };

      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const refilter = () => {
        category = dialog.querySelector('#wf-lib-category').value;
        const query = dialog.querySelector('#wf-lib-search').value.trim().toLowerCase();
        search = new Map([['找资料','资料检索'],['修论文','论文修订'],['改论文','论文修订']]).get(query) || query;
        listEl.innerHTML = renderBody();
        bindRows();
      };
      dialog.querySelector('#wf-lib-category').onchange = refilter;
      dialog.querySelector('#wf-lib-search').oninput = refilter;
      dialog.querySelector('#wf-lib-new').onclick = () => void createNewWorkflow();
      dialog.querySelector('#wf-lib-save-cur').onclick = () => openSaveWorkflowModal();
      dialog.querySelectorAll('[data-lib-scope]').forEach((b) => {
        b.onclick = () => {
          scopeFilter = b.dataset.libScope;
          dialog.querySelectorAll('[data-lib-scope]').forEach((x) => x.classList.toggle('active', x === b));
          listEl.innerHTML = renderBody();
          bindRows();
        };
      });
      bindRows();
      if (projId) {
        void refreshWorkflowAssets().then(() => {
          if (listEl.isConnected) {
            listEl.innerHTML = renderBody();
            bindRows();
          }
        });
      }
    },
  );
}

function openSaveWorkflowModal({ forceNew = false, initialName = '', initialDesc = '', graphOverride = null } = {}) {
  const { draftGraph, editSerial } = wf;
  // When the canvas shows a run, copy its snapshot without relinking the editable graph.
  if (!graphOverride && wf.canvasMode === 'run' && wf.runState?.graph) {
    graphOverride = wf.runState.graph;
    forceNew = true;
    initialName = graphOverride.name;
  }
  const linked = !forceNew && wf.activeTemplateMeta && !wf.activeTemplateMeta.builtin ? wf.activeTemplateMeta : null;
  const proj = state.projectDetails.get(state.activeProjectId);
  const initName = initialName || linked?.name || wf.draftGraph.name || '未命名工作流';
  const initDesc = initialDesc || linked?.description || '';
  const initScope = linked?.scope || 'global';

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">存入工作流库</h2>
        <p class="modal-sub">${
          wf.activeTemplateMeta?.builtin && !forceNew
            ? '系统推荐工作流为只读，保存后将另存为你自己的可复用工作流'
            : '按下方范围保存供其他群复用，当前运行保持原样。'
        }</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="wfsave-form" class="modal-body">
      <div id="wfsave-err" class="form-error" hidden></div>
      ${
        linked
          ? `<div class="segmented">
              <button type="button" class="seg-btn active" data-save-mode="update">覆盖「${escapeHtml(linked.name)}」(v${linked.revision})</button>
              <button type="button" class="seg-btn" data-save-mode="new">另存为新工作流</button>
            </div>`
          : ''
      }
      <div class="field-group">
        <label class="ins-label" for="wfsave-name">工作流名称</label>
        <input id="wfsave-name" class="input" type="text" required maxlength="80" placeholder="例如：需求评审与前后端交付" value="${escapeHtml(
          initName,
        )}" />
      </div>
      <div class="field-group">
        <label class="ins-label" for="wfsave-desc">简介（可选）</label>
        <input id="wfsave-desc" class="input" type="text" maxlength="500" placeholder="简述适用场景…" value="${escapeHtml(initDesc)}" />
      </div>
      <div class="field-group">
        <label class="ins-label" for="wfsave-scope">保存范围</label>
        <select id="wfsave-scope" class="select">
          <option value="global" ${initScope === 'global' ? 'selected' : ''}>全局复用（所有项目可见）</option>
          ${
            state.activeProjectId
              ? `<option value="project" ${initScope === 'project' ? 'selected' : ''}>仅本项目（${escapeHtml(
                  proj?.name || state.activeProjectId,
                )}）</option>`
              : ''
          }
        </select>
      </div>
    </form>
    <div class="modal-foot">
      <span class="card-actor-role">只保存到库，不更改本群默认流程。</span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="wfsave-form" class="btn btn-primary" id="wfsave-btn">存入工作流库</button>
      </div>
    </div>
    `,
    (dialog) => {
      let saveMode = linked ? 'update' : 'new';
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      dialog.querySelectorAll('[data-save-mode]').forEach((b) => {
        b.onclick = () => {
          saveMode = b.dataset.saveMode;
          dialog.querySelectorAll('[data-save-mode]').forEach((x) => x.classList.toggle('active', x === b));
        };
      });
      dialog.querySelector('#wfsave-form').onsubmit = async (e) => {
        e.preventDefault();
        if (wf.draftGraph !== draftGraph || wf.editSerial !== editSerial) {
          closeModal();
          return toast('工作流已变化，请重新打开保存窗口');
        }
        const errBox = dialog.querySelector('#wfsave-err');
        const btn = dialog.querySelector('#wfsave-btn');
        errBox.hidden = true;
        btn.disabled = true;
        try {
          const name = stripCtrl(dialog.querySelector('#wfsave-name').value, 80);
          if (!name) throw new Error('请输入工作流名称');
          const description = dialog.querySelector('#wfsave-desc').value.trim().slice(0, 500);
          const scope = dialog.querySelector('#wfsave-scope').value;
          const project_id = scope === 'project' ? state.activeProjectId : null;
          const cleanGraph = sanitizeGraphForApi(graphOverride || wf.draftGraph);
          cleanGraph.name = name;
          delete cleanGraph.source_workflow_id;

          let saved;
          if (saveMode === 'update' && linked) {
            saved = await api.updateWorkflowTemplate(linked.id, {
              revision: linked.revision,
              name,
              description,
              scope,
              project_id,
              graph: cleanGraph,
            });
          } else {
            saved = await api.createWorkflowTemplate({
              name,
              description,
              scope,
              project_id,
              graph: cleanGraph,
            });
          }
          if (wf.draftGraph !== draftGraph || wf.editSerial !== editSerial) return;
          if (!graphOverride && (draftGraph.name !== saved.name || draftGraph.source_workflow_id !== saved.id)) {
            wf.draftGraph.name = saved.name;
            wf.draftGraph.source_workflow_id = saved.id;
            markDraftDirty();
          }
          await refreshWorkflowAssets();
          if (draftGraph !== wf.draftGraph) return;
          if (!graphOverride) wf.activeTemplateMeta = wf.workflows.find((w) => w.id === saved.id) || saved;
          if (btn.isConnected) closeModal();
          toast(`${saveMode === 'update' ? '已更新库中工作流' : '已存入工作流库'}「${saved.name}」，本群默认流程未更改`);
          renderWorkflowWorkspace();
        } catch (err) {
          if (err.status === 409) {
            await refreshWorkflowAssets();
            errBox.textContent = '该已保存工作流已被其他操作更新（409），已刷新最新版本，请重开弹窗核对后再覆盖或另存为。';
          } else {
            errBox.textContent = err.message;
          }
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

function openSaveNodeAsModuleModal(rawNode) {
  const disp = resolveDisplayNode(rawNode, wf.modulesById);
  const hasSeatConfig = disp.mode !== 'human' && disp.agents.length > 0;
  const hasSeatOverrides = Object.keys(disp.agent_overrides || {}).length > 0;
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">保存为可复用步骤</h2>
        <p class="modal-sub">将本步骤的任务、模式与出口保存至「我的步骤」，供其他画布复用。</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="wfsavemod-form" class="modal-body">
      <div id="wfsavemod-err" class="form-error" hidden></div>
      <div class="field-group">
        <label class="ins-label" for="wfsavemod-name">步骤名称（1–60 字，支持中文）</label>
        <input id="wfsavemod-name" class="input" type="text" required maxlength="60" value="${escapeHtml(disp.name || '')}" placeholder="例如：并行代码实现 / 安全审计" />
      </div>
      <div class="field-group">
        <label class="ins-label" for="wfsavemod-task">默认步骤任务（拖入画布后自动带入）</label>
        <textarea id="wfsavemod-task" class="textarea" rows="3">${escapeHtml(disp.task || '')}</textarea>
      </div>
      ${
        hasSeatConfig
          ? `<label class="clean-check">
              <input id="wfsavemod-seats" type="checkbox" ${hasSeatOverrides || disp.route_agent || disp.merge_agent ? 'checked' : ''} />
              <span>同时保留席位分工${disp.merge_agent ? '、合并 Agent' : ''}和阶段角色卡（${disp.agents.map((s) => '@' + escapeHtml(s)).join('、')}）</span>
            </label>`
          : ''
      }
      ${disp.route_policy === 'designated' ? '<span class="card-actor-role">不保留席位时，复用步骤将自动选线。</span>' : ''}
    </form>
    <div class="modal-foot">
      <span class="card-actor-role">不保存当前画布坐标与上游连线</span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="wfsavemod-form" class="btn btn-primary" id="wfsavemod-btn">保存步骤</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      dialog.querySelector('#wfsavemod-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#wfsavemod-err');
        const btn = dialog.querySelector('#wfsavemod-btn');
        errBox.hidden = true;
        btn.disabled = true;
        try {
          const name = stripCtrl(dialog.querySelector('#wfsavemod-name').value, 60);
          if (!name) throw new Error('请输入步骤名称');
          const task = dialog.querySelector('#wfsavemod-task').value;
          const includeSeats = Boolean(dialog.querySelector('#wfsavemod-seats')?.checked);
          const moduleBody = buildModulePayloadFromNode({ ...rawNode, task }, wf.modulesById, name, { includeSeats });
          const created = await api.createWorkflowModule({ name, module: moduleBody });
          await refreshWorkflowAssets();
          closeModal();
          toast(`已保存可复用步骤「${created.name}」`);
          renderWorkflowWorkspace();
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

export function workflowRouteCount(node, graph) {
  return node.outputs.filter(out => node.mode !== 'round_robin' || out !== 'round_limit')
    .reduce((n, out) => n + Math.max(1, outputEdges(graph, node.id, out).length), 0);
}

export function routeSeatOptions(node, seats, role = 'route_agent') {
  const first = node.agents[0];
  const selected = node[role];
  return `<option value="">本块第一席 · ${first ? '@' + escapeHtml(first) : '待选席位'}</option>
    ${selected && !seats.includes(selected)
      ? `<option selected disabled value="${escapeHtml(selected)}">@${escapeHtml(selected)}（${role === 'merge_agent' ? '不在本块' : '不在本群'}）</option>` : ''}
    ${seats.map(sid => `<option value="${escapeHtml(sid)}" ${sid === selected ? 'selected' : ''}>固定 · @${escapeHtml(sid)}</option>`).join('')}`;
}

function mergeAgentPicker(node, prefix, readonly = false) {
  if (node.mode !== 'worktree') return '';
  return `<div class="field-group">
    <label class="ins-label" for="${prefix}-merge-agent">合并 Agent</label>
    <select id="${prefix}-merge-agent" class="select" ${readonly ? 'disabled' : ''}>
      ${routeSeatOptions(node, node.agents, 'merge_agent')}
    </select>
    <div class="wf-wt-hint">各席位从同一份快照并行开发。开始和结束时核对主目录，发现变化就交给合并 Agent 处理。无法合并时保留两个分支，等你选择。</div>
  </div>`;
}

function setMergeAgent(raw, sid, modules) {
  if (sid) raw.merge_agent = sid;
  else if (modules?.get(raw.module)?.merge_agent) raw.merge_agent = null;
  else delete raw.merge_agent;
}

function lockedParallelStep(live) {
  const current = live?.entries?.find(entry => entry.id === live.current_entry_id);
  if (!current?.base_commit) return '';
  const raw = wf.draftGraph.nodes.find(step => step.id === current.node_id);
  if (!raw) return '';
  const node = resolveDisplayNode(raw, wf.modulesById);
  return node.mode === 'single' ? node.id : '';
}

// The settings drawer edits the same graph as the canvas, never a run snapshot.
export function workflowSettings() {
  if (wf.chatId !== state.activeChatId || !wf.chatId) return null;
  const live = getActiveWorkflowRun();
  const liveReviewers = Object.values(live?.nodes || {})
    .filter(n => n.route_policy === 'reviewer' && n.route_agent)
    .map(n => `${n.name || n.id} → @${n.route_agent}`);
  const graph = wf.draftGraph;
  const steps = graph.nodes.map(raw => resolveDisplayNode(raw, wf.modulesById))
    .filter(n => n.kind === 'step').map(node => ({
      id: node.id, name: node.name, agents: node.agents, route_agent: node.route_agent,
      policy: node.route_policy, label: ROUTE_POLICIES[node.route_policy],
      routes: workflowRouteCount(node, graph),
    }));
  return { name: graph.name, steps, revision: wf.draftRevision, dirty: wf.dirty,
    conflict: wf.conflictMsg, loading: wf.loading && !wf.savedGraph && !wf.dirty,
    liveId: live?.id, liveName: live?.graph?.name, liveReviewers, editSerial: wf.editSerial };
}

export function setWorkflowReviewer(id, seat, editSerial) {
  const raw = wf.draftGraph.nodes.find(n => n.id === id);
  if (!raw || wf.chatId !== state.activeChatId || wf.editSerial !== editSerial) {
    toast('流程已变化，请重新选择');
    return;
  }
  const node = resolveDisplayNode(raw, wf.modulesById);
  if (!['reviewer', 'auto'].includes(node.route_policy) || workflowRouteCount(node, wf.draftGraph) < 2) return;
  if (seat && !state.chatData?.participants?.some(p => p.id === seat)) return;
  raw.route_policy = 'reviewer';
  raw.route_agent = seat || null;
  markDraftDirty();
  renderWorkflowWorkspace();
}

export function selectWorkflowDraft(id) {
  wf.canvasMode = 'draft';
  wf.selection = id ? {type:'node', id} : null;
  wf.floatingMenu = null;
}

export { saveDraft as saveWorkflowDefault };

function routeEditorHtml(node, {graph, readonly = false, prefix = 'wfi'} = {}) {
  const disabled = readonly ? 'disabled' : '';
  const policies = policyOptions(node.mode).filter(p => node.mode !== 'single' || node.agents.length > 1 ||
    ['reviewer','manual','auto',node.route_policy].includes(p));
  const seats = (state.chatData?.participants || []).map(p => p.id);
  const routes = workflowRouteCount(node, graph);
  return `<div class="wf-ins-section wf-route-editor">
    ${node.mode === 'review_panel' ? '<div class="card-actor-role">多人审查时，若无特别分工，提示各席优先交叉审查他人负责的分区。参与实现的成员也可以审查。</div>' : ''}
    <div class="ins-row"><strong>出口与去向</strong>
      ${readonly ? '' : `<button type="button" class="link-btn" id="${prefix}-add-output">＋ 新建出口</button>`}
    </div>
    <div class="ins-row">
      <label class="ins-label" for="${prefix}-route-policy">选线方式</label>
      <select id="${prefix}-route-policy" class="select" ${readonly || policies.length === 1 ? 'disabled' : ''}>
        ${policies.map(p => `<option value="${p}" ${node.route_policy === p ? 'selected' : ''}
          ${p === 'designated' && !node.agents.length ? 'disabled' : ''}>${ROUTE_POLICIES[p]}</option>`).join('')}
      </select>
    </div>
    ${node.route_policy === 'reviewer' ? graph && routes === 1
      ? '<span class="card-actor-role">唯一去向自动交接</span>'
      : `<div class="ins-row">
        <label class="ins-label" for="${prefix}-route-agent">选线审查人</label>
        <select id="${prefix}-route-agent" class="select" ${disabled}>
          ${routeSeatOptions(node, seats)}
        </select>
      </div>` : ''}
    ${node.route_policy === 'designated' ? `<div class="ins-row">
      <label class="ins-label" for="${prefix}-route-agent">指定席位</label>
      <select id="${prefix}-route-agent" class="select" ${disabled} required>
        ${node.agents.includes(node.route_agent) ? '' : '<option value="">请选择席位</option>'}
        ${node.agents.map(sid => `<option value="${escapeHtml(sid)}" ${sid === node.route_agent ? 'selected' : ''}>@${escapeHtml(sid)}</option>`).join('')}
      </select>
    </div>` : ''}
    ${node.outputs.map(out => {
      const id = escapeHtml(out);
      const name = escapeHtml(node.output_labels[out] || out);
      const links = outputEdges(graph, node.id, out);
      const canRemove = !readonly && node.outputs.length > 1 && !requiredOutputs(node).includes(out);
      return `<div class="wf-output-row">
        <div class="ins-row">
          <input type="text" class="input" data-${prefix}-out-label="${id}" maxlength="40" value="${name}" aria-label="出口名称 ${name}" ${disabled} />
          ${links.length ? '' : `<label class="clean-check" title="未连线时暂停等待人工">
            <input type="checkbox" data-${prefix}-pause="${id}" ${node.pause_outputs.includes(out) ? 'checked' : ''} ${disabled} />暂停</label>`}
          ${canRemove ? `<button type="button" class="link-btn" data-${prefix}-remove-out="${id}" aria-label="删除出口 ${name}">删除</button>` : ''}
        </div>
        <textarea class="textarea" data-${prefix}-out-condition="${id}" aria-label="出口条件 ${name}" rows="1"
          maxlength="500" placeholder="何时选择此出口（可选）" ${disabled}>${escapeHtml(node.output_conditions[out] || '')}</textarea>
        ${links.length > 1 ? '<span class="card-actor-role">每次选择一个去向</span>' : ''}
        ${links.map(edge => {
          const dst = graph.nodes.find(n => n.id === edge.target);
          const target = dst ? resolveDisplayNode(dst, wf.modulesById).name : '暂停';
          const label = edge.label && edge.label !== node.output_labels[out] ? edge.label + ' · ' : '';
          return `<button type="button" class="link-btn wf-output-link" data-wfi-route="${escapeHtml(edge.id)}">
            → ${escapeHtml(label + target)}${edge.condition ? `<span class="card-actor-role">${escapeHtml(edge.condition)}</span>` : ''}</button>`;
        }).join('')}
      </div>`;
    }).join('')}
  </div>`;
}

function bindRouteEditor(root, raw, {graph, modules, prefix = 'wfi', redraw, edited}) {
  const node = () => resolveDisplayNode(raw, modules);
  root.querySelector(`#${prefix}-route-policy`).onchange = e => {
    raw.route_policy = e.target.value;
    if (raw.route_policy === 'designated') raw.route_agent = node().agents[0];
    else delete raw.route_agent;
    redraw();
  };
  root.querySelector(`#${prefix}-route-agent`)?.addEventListener('change', e => {
    raw.route_policy = node().route_policy;
    // An explicit null clears an inherited module reviewer.
    raw.route_agent = e.target.value || null;
    edited();
  });
  root.querySelector(`#${prefix}-add-output`).onclick = () => {
    if (graph) return openBranchModal(raw);
    const disp = node();
    let idx = disp.outputs.length + 1;
    while (Object.values(disp.output_labels).includes(`分支 ${idx}`)) idx++;
    const out = addWorkflowOutput(raw, modules, `分支 ${idx}`);
    redraw();
    root.querySelector(`[data-${prefix}-out-label="${out}"]`)?.select();
  };
  const bindEach = (key, fn) => {
    const attr = `data-${prefix}-${key}`;
    root.querySelectorAll(`[${attr}]`).forEach(el => fn(el, el.getAttribute(attr)));
  };
  bindEach('out-label', (el, out) => {
    el.oninput = () => {
      const disp = node();
      const value = stripCtrl(el.value, 40) || BUILTIN_OUTPUT_LABELS[out] || out;
      for (const edge of outputEdges(graph, raw.id, out)) {
        if (edge.label === disp.output_labels[out]) delete edge.label;
      }
      raw.output_labels = {...disp.output_labels, [out]:value};
      edited(true);
    };
    el.onblur = () => { el.value = node().output_labels[out]; };
  });
  bindEach('out-condition', (el, out) => {
    el.oninput = () => {
      const value = stripCtrl(el.value,500);
      raw.output_conditions = {...node().output_conditions};
      if (value) raw.output_conditions[out] = value;
      else delete raw.output_conditions[out];
      edited();
    };
  });
  bindEach('pause', (el, out) => {
    el.onchange = () => {
      const values = new Set(node().pause_outputs);
      if (el.checked) values.add(out);
      else values.delete(out);
      raw.pause_outputs = [...values];
      edited();
    };
  });
  bindEach('remove-out', (el, out) => {
    el.onclick = () => {
      const remove = () => {
        removeWorkflowOutput(graph, raw, modules, out);
        redraw();
      };
      const count = outputEdges(graph, raw.id, out).length;
      if (!count) return remove();
      openModal(`<div class="modal-head"><h2 class="modal-title">删除「${escapeHtml(node().output_labels[out])}」？</h2></div>
        <div class="modal-body">同时移除该出口的 ${count} 条连线，保留目标步骤。</div>
        <div class="modal-foot"><button class="btn btn-secondary">取消</button>
          <button class="btn btn-danger" id="wf-branch-delete">删除出口</button></div>`, dialog => {
        dialog.querySelector('.btn-secondary').onclick = closeModal;
        dialog.querySelector('#wf-branch-delete').onclick = () => {
          closeModal();
          if (graph === wf.draftGraph && graph.nodes.includes(raw)) remove();
        };
      });
    };
  });
}

export function toggleModuleSeat(mod, sid) {
  const seats = mod.agents || [];
  mod.agents = seats.includes(sid) ? seats.filter(id => id !== sid) : [...seats, sid];
  if (!mod.agents.includes(mod.merge_agent)) delete mod.merge_agent;
  if (mod.route_policy === 'designated' && !mod.agents.includes(mod.route_agent)) {
    mod.route_policy = 'auto';
    delete mod.route_agent;
  }
}

function openModuleEditorModal(existingMod) {
  const isNew = !existingMod;
  const mod = existingMod || {
    id: '',
    revision: 0,
    builtin: false,
    customized: false,
    name: '',
    mode: 'single',
    agents: [],
    prompt: '',
    default_task: '',
    outputs: ['completed'],
    output_labels: { completed: '完成后' },
    pause_outputs: [],
  };

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${isNew ? '新建可复用步骤' : `编辑步骤 · ${escapeHtml(mod.name)}`}</h2>
        <p class="modal-sub">${
          mod.builtin
            ? `系统内置步骤（v${mod.revision}${mod.customized ? ' · 已自定义' : ''}）；修改仅影响后续草稿与新运行`
            : isNew
              ? '保存后将出现在左侧「我的步骤」，可直接拖入任意画布'
              : `自建步骤（v${mod.revision}）；删除不影响已启动运行的快照`
        }</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="wfm-form" class="modal-body">
      <div id="wfm-err" class="form-error" hidden></div>
      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="wfm-name">步骤名称</label>
          <input id="wfm-name" class="input" type="text" required maxlength="60" placeholder="例如：代码安全检查" value="${escapeHtml(
            mod.name || '',
          )}" />
        </div>
        <div class="field-group">
          <label class="ins-label" for="wfm-mode">执行模式</label>
          <select id="wfm-mode" class="select">
            <option value="single" ${mod.mode === 'single' ? 'selected' : ''}>单席执行 / 顺序接力</option>
            <option value="worktree" ${mod.mode === 'worktree' ? 'selected' : ''}>并行实现 (Git Worktree)</option>
            <option value="round_robin" ${mod.mode === 'round_robin' ? 'selected' : ''}>多席讨论</option>
            <option value="review_panel" ${mod.mode === 'review_panel' ? 'selected' : ''}>审查评审</option>
            <option value="human" ${mod.mode === 'human' ? 'selected' : ''}>人工确认门</option>
          </select>
        </div>
      </div>
      <div class="field-group">
        <div id="wfm-rounds-field" ${mod.mode === 'round_robin' ? '' : 'hidden'}>${roundLimitField('wfm-rounds', mod.max_rounds, 100)}</div>
        <label class="ins-label" for="wfm-task">默认步骤任务（拖入画布时自动填充）</label>
        <textarea id="wfm-task" class="textarea" rows="2" placeholder="可选：描述该步骤默认要完成的任务…">${escapeHtml(
          mod.default_task || '',
        )}</textarea>
      </div>
      <div class="field-group">
        <label class="ins-label" for="wfm-prompt">步骤说明（提示词模板）</label>
        <textarea id="wfm-prompt" class="textarea" rows="3" placeholder="说明目标、检查项与交付规范…">${escapeHtml(
          mod.prompt || '',
        )}</textarea>
      </div>
      <div id="wfm-routes"></div>
    </form>
    <div class="modal-foot">
      <div>
        ${
          !isNew && !mod.builtin
            ? `<button type="button" class="btn btn-danger btn-xs" id="wfm-delete">删除步骤</button>`
            : !isNew && mod.builtin && mod.customized
              ? `<button type="button" class="btn btn-secondary btn-xs" id="wfm-delete">恢复系统默认</button>`
              : `<span class="card-actor-role">${mod.builtin ? '系统内置默认步骤' : '保存后自动分配 ID'}</span>`
        }
      </div>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="wfm-form" class="btn btn-primary" id="wfm-save">保存步骤</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      dialog.querySelector('#wfm-delete')?.addEventListener('click', async (e) => {
        const btn = e.currentTarget;
        const errBox = dialog.querySelector('#wfm-err');
        btn.disabled = true;
        errBox.hidden = true;
        try {
          const res = await api.deleteWorkflowModule(mod.id);
          await refreshWorkflowAssets();
          wf.validationStale = true;
          closeModal();
          toast(res.restored ? `已将「${mod.name}」恢复为系统默认` : `已删除步骤「${mod.name}」`);
          await validateDraft({ silent: true });
          renderWorkflowWorkspace();
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      });


      const working = structuredClone(mod);
      const routes = dialog.querySelector('#wfm-routes');
      const seats = new Set([...(mod.agents || []), ...(state.chatData?.participants || []).map(p => p.id)]);
      const redraw = () => {
        const node = resolveDisplayNode(working);
        const picker = node.mode !== 'human' && seats.size ? `<div class="field-group">
          <span class="ins-label">默认席位（可选）</span>
          <div class="wf-seat-picker">${[...seats].map(sid => {
            const index = node.agents.indexOf(sid);
            const checked = index >= 0;
            return `<button type="button" class="wf-seat-chip${checked ? ' active' : ''}" data-wfm-seat="${escapeHtml(sid)}"
              aria-pressed="${checked}">${checked && node.agents.length > 1 ? (index + 1) + '. ' : ''}@${escapeHtml(sid)}</button>`;
          }).join('')}</div></div>` : '';
        routes.innerHTML = picker + mergeAgentPicker(node, 'wfm') + routeEditorHtml(node, {prefix:'wfm'});
        routes.querySelector('#wfm-merge-agent')?.addEventListener('change', e => setMergeAgent(working, e.currentTarget.value));
        routes.querySelectorAll('[data-wfm-seat]').forEach(b => {
          b.onclick = () => {
            toggleModuleSeat(working, b.dataset.wfmSeat);
            redraw();
          };
        });
        bindRouteEditor(routes, working, {prefix:'wfm',redraw,edited:() => {}});
      };
      redraw();
      bindRoundLimit(dialog, 'wfm-rounds', limit => {
        working.max_rounds = limit;
        redraw();
      });
      dialog.querySelector('#wfm-mode').addEventListener('change', e => {
        dialog.querySelector('#wfm-rounds-field').hidden = e.target.value !== 'round_robin';
        syncNodeModeAndEdges(null, working, e.target.value);
        e.target.value = working.mode;
        redraw();
      });
      dialog.querySelector('#wfm-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#wfm-err');
        const btn = dialog.querySelector('#wfm-save');
        errBox.hidden = true;
        btn.disabled = true;
        try {
          const name = stripCtrl(dialog.querySelector('#wfm-name').value, 60);
          if (!name) throw new Error('请输入步骤名称');
          const body = buildModulePayloadFromNode(working, null, name, {includeSeats:true});
          body.prompt = dialog.querySelector('#wfm-prompt').value;
          body.default_task = dialog.querySelector('#wfm-task').value;

          if (isNew) {
            await api.createWorkflowModule({ name, module: body });
          } else {
            await api.saveWorkflowModule(mod.id, { revision: mod.revision, module: body });
          }
          await refreshWorkflowAssets();
          wf.validationStale = true;
          closeModal();
          toast(`已保存步骤「${name}」`);
          await validateDraft({ silent: true });
          renderWorkflowWorkspace();
        } catch (err) {
          if (err.status === 409) {
            await refreshWorkflowAssets();
            errBox.textContent = '步骤版本已更新（409），请重新打开后保存。';
          } else {
            errBox.textContent = err.message;
          }
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

async function openStartRunModal() {
  const cid = state.activeChatId;
  if (!cid) return;
  const active = getActiveWorkflowRun();
  if (active) {
    wf.canvasMode = 'run';
    wf.runDockCollapsed = false;
    wf.selectedRunId = active.id;
    const entry = active.entries?.find(e => e.id === active.current_entry_id);
    if (active.workflow_id && active.status === 'waiting_human' && entry && !pendingMerge(active) && !requiresRouteSelection(entry, active.nodes?.[entry.node_id])) {
      await submitWorkflowAction({ action: 'reconnect' }, active);
    } else {
      await refreshWorkflowRun(cid, active.id);
    }
    return;
  }
  const { draftGraph, draftRevision, editSerial, dirty: temporary } = wf;
  const current = () => state.activeChatId === cid && wf.draftGraph === draftGraph &&
    wf.draftRevision === draftRevision && wf.editSerial === editSerial && wf.dirty === temporary;
  clearTimeout(validateTimer);
  const check = await validateDraft({ silent: true });
  if (!current()) return;
  if (!check || !check.valid) {
    toast('启动前请先处理画布下方标记的问题');
    return;
  }
  const version = temporary ? '当前修改' : `本群流程 v${draftRevision}`;
  const chat = state.chatData?.chat;
  const defaultDesc = chat?.contract_id
    ? `默认引用当前冻结定稿 #${chat.contract_id}`
    : '默认引用最近一条公开用户发言（若无则为空）';
  const publicAttMsgs = (state.chatData?.events || [])
    .filter((ev) => ev.visibility !== 'private' && Array.isArray(ev.attachments) && ev.attachments.length)
    .slice(-5);

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">启动「${escapeHtml(wf.draftGraph.name)}」</h2>
        <p class="modal-sub">${temporary
          ? '修改仅用于本次运行，保留运行记录，不更改本群默认流程或工作流库。'
          : '使用本群默认流程。后续修改可在暂停后应用。'}</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="wfs-form" class="modal-body">
      <div id="wfs-err" class="form-error" hidden></div>
      ${
        check.warnings?.length
          ? `<div class="fwd-share-warn">
              <strong>校验提示（${check.warnings.length}）：</strong>
              <ul class="gate-sec-list" style="margin-top:4px">${check.warnings
                .map((w) => `<li>@${escapeHtml(w.agent)}：${escapeHtml(w.message)}</li>`)
                .join('')}</ul>
            </div>`
          : ''
      }
      <div class="field-group">
        <label class="ins-label" for="wfs-input">本次任务输入（可选）</label>
        <textarea id="wfs-input" class="textarea" rows="3" placeholder="填写本次运行的具体需求或验收重点…"></textarea>
      </div>
      <details id="wfs-rules" hidden></details>
      <div class="field-group">
        <label class="ins-label" for="wfs-ref-mode">引用公开消息（附带资料按席位资料库授权下发）</label>
        <select id="wfs-ref-mode" class="select">
          <option value="default">${escapeHtml(defaultDesc)}</option>
          <option value="none">不携带默认引用</option>
          <option value="custom">手动指定公开消息编号</option>
        </select>
      </div>
      <div class="field-group" id="wfs-refs-wrap" hidden>
        <label class="ins-label" for="wfs-refs">公开消息编号（逗号分隔）</label>
        <input id="wfs-refs" class="input mono" type="text" placeholder="如 12, 18" />
        ${
          publicAttMsgs.length
            ? `<div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:4px">
                <span class="card-actor-role">含附件消息：</span>
                ${publicAttMsgs
                  .map(
                    (m) =>
                      `<button type="button" class="btn btn-ghost btn-xs mono" data-wfs-add-ref="${m.seq || m.id}">#${m.seq || m.id} (${escapeHtml(
                        m.attachments[0]?.name || '附件',
                      )})</button>`,
                  )
                  .join('')}
              </div>`
            : ''
        }
      </div>
    </form>
    <div class="modal-foot">
      <span class="mono" style="font-size:11px;color:var(--text-muted)">${version}</span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="wfs-form" class="btn btn-ok" id="wfs-submit">${startRunLabel(temporary)}</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      bindStartRules(dialog, state.projectDetails.get(state.activeProjectId));
      const modeSel = dialog.querySelector('#wfs-ref-mode');
      const refsWrap = dialog.querySelector('#wfs-refs-wrap');
      const refsInp = dialog.querySelector('#wfs-refs');
      modeSel.onchange = () => {
        refsWrap.hidden = modeSel.value !== 'custom';
      };
      dialog.querySelectorAll('[data-wfs-add-ref]').forEach((b) => {
        b.onclick = () => {
          const id = b.dataset.wfsAddRef;
          const cur = parseListInput(refsInp.value).map((x) => x.replace(/^#/, ''));
          if (!cur.includes(id)) cur.push(id);
          refsInp.value = cur.join(', ');
        };
      });
      dialog.querySelector('#wfs-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#wfs-err');
        const btn = dialog.querySelector('#wfs-submit');
        if (btn.disabled) return;
        errBox.hidden = true;
        try {
          if (!current()) throw new Error('工作流已变化，请核对后重新运行');
          const payload = {
            revision: draftRevision,
            input: dialog.querySelector('#wfs-input').value.trim(),
          };
          if (temporary) payload.graph = sanitizeGraphForApi(draftGraph);
          if (modeSel.value === 'none') {
            payload.refs = [];
          } else if (modeSel.value === 'custom') {
            const ids = parseListInput(dialog.querySelector('#wfs-refs').value).map((s) => Number(s.replace(/^#/, '')));
            if (!ids.length || ids.some((n) => !Number.isInteger(n) || n < 1)) {
              throw new Error('请输入有效的正整数公开消息编号');
            }
            payload.refs = [...new Set(ids)];
          }
          const sig = JSON.stringify(payload);
          if (!wf.startRetry || wf.startRetry.sig !== sig) {
            wf.startRetry = { sig, requestId: `wf-start-${crypto.randomUUID()}` };
          }
          payload.request_id = wf.startRetry.requestId;
          btn.disabled = true;
          btn.textContent = '启动中…';
          const started = await api.startWorkflowRun(cid, payload);
          if (state.activeChatId !== cid || payload.request_id !== wf.startRetry?.requestId) return;
          wf.startRetry = null;
          ++wf.refreshSerial;
          wf.selectedRunId = started.id;
          wf.runState = started;
          observeWorkflow(null, started, true);
          wf.overviewRun = started;
          wf.canvasMode = 'run';
          wf.runDockCollapsed = false;
          if (btn.isConnected) closeModal();
          toast('工作流已启动');
          await Promise.all([refreshWorkflowRun(cid, started.id), hooks.onRefreshChat()]);
        } catch (err) {
          if (err.status === 409 && state.activeChatId === cid) {
            await refreshWorkflowRun(cid, null, { silent: true });
            if (state.activeChatId === cid && getActiveWorkflowRun()) {
              closeModal();
              wf.canvasMode = 'run';
              wf.runDockCollapsed = false;
              renderWorkflowWorkspace();
              return;
            }
          }
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
          btn.textContent = startRunLabel(temporary);
        }
      };
    },
  );
}

// ==================== HUMAN RUN ACTIONS (IDEMPOTENT REQUEST_ID) ====================
function pendingMerge(run) {
  if (run?.status !== 'waiting_human') return null;
  const review = run.entries?.find(e => e.id === run.current_entry_id)?.merge_review;
  return ['decision','error','reviewing'].includes(review?.state) ? review : null;
}

// The backend owns the deadline. All views share one display timer, never a write request.
let mergeClock = null;
function syncMergeClock(review) {
  const timed = review?.state === 'decision' && review.auto_choice && review.deadline_ms;
  const id = timed ? `${review.key}:${review.deadline_ms}` : null;
  if (id === mergeClock?.id) return;
  if (mergeClock) {
    clearTimeout(mergeClock.timer);
    const form = $('wf-merge-form');
    if (form?.dataset?.mergeTimed === mergeClock.key && !wf.busyAction) closeModal();
    mergeClock = null;
  }
  if (!timed) return;
  const until = Date.now() + (review.deadline_ms - (review.server_ms || Date.now()));
  const clock = mergeClock = {id, key:review.key, until};
  const tick = () => {
    if (clock !== mergeClock) return;
    const ms = until - Date.now();
    for (const el of document.querySelectorAll?.('[data-wf-countdown]') || []) {
      if (el.dataset.wfCountdown === review.key) el.textContent = mergeCountdownText(review, ms);
    }
    if (ms > 0) {
      clock.timer = setTimeout(tick, Math.min(ms, 1000));
    } else {
      // Let the scheduler publish the selected tree. SSE can also complete this refresh first.
      clock.timer = setTimeout(() => {
        if (mergeClock === clock && !wf.busyAction) void refreshWorkflowRun();
      }, 500);
    }
  };
  tick();
}

function mergeCountdownText(review, ms) {
  const target = review[review.auto_choice + '_label'] || '工作台版本';
  return ms > 0 ? `${Math.ceil(ms / 1000)} 秒后自动采用「${target}」并继续` : '倒计时结束，正在核对合并结果…';
}

export function mergeCountdownHtml(review) {
  if (review?.state !== 'decision') return '';
  if (!review.deadline_ms || !review.auto_choice) return review.hold_reason
    ? `<span class="wf-merge-countdown">${escapeHtml(review.hold_reason)}</span>` : '';
  const ms = mergeClock?.key === review.key ? mergeClock.until - Date.now() : review.deadline_ms - (review.server_ms || Date.now());
  return `<span class="wf-merge-countdown" role="timer" data-wf-countdown="${escapeHtml(review.key)}">${escapeHtml(mergeCountdownText(review, ms))}</span>`;
}

export async function submitWorkflowAction(actionPayload, run = wf.runState, onError) {
  const cid = state.activeChatId;
  if (!cid || !run || wf.busyAction) return;
  const entryId = run.current_entry_id;
  const restarting = actionPayload.action === 'restart';
  if (!entryId && !restarting) return;
  const active = getActiveWorkflowRun();
  const review = pendingMerge(active);
  if (actionPayload.action === 'restore_merge') {
    const live = wf.overviewRun;
    const saved = live?.entries?.find(e => e.id === actionPayload.entry_id)?.merge_review;
    if (wf.chatId !== cid || live?.id !== run.id || !['completed','waiting_human'].includes(live.status) ||
        live.current_entry_id !== actionPayload.current_entry_id || review || !saved?.can_restore || !saved.key || saved.key !== actionPayload.key) {
      onError?.(new Error('运行状态已变化，请重新打开 Git 树核对回退位置。'));
      return;
    }
  } else if (['resolve_merge','recheck_merge','hold_merge'].includes(actionPayload.action)) {
    if (wf.chatId !== cid || active?.id !== run.id || active.current_entry_id !== entryId ||
        !review?.key || review.key !== actionPayload.key || (actionPayload.action !== 'recheck_merge' && review.state !== 'decision') ||
        (actionPayload.action === 'hold_merge' && !review.deadline_ms)) {
      onError?.(new Error('合并状态已变化，请关闭后重新查看。'));
      return;
    }
  } else if (review && actionPayload.action !== 'cancel' && !(review.state !== 'decision' && actionPayload.action === 'resume')) {
    toast('请先查看合并说明');
    return;
  }

  const base = { entry_id: entryId, ...actionPayload };
  const retryKey = `${run.id}:${entryId}:${JSON.stringify(base)}`;
  let reqId = wf.actionRetries.get(retryKey);
  if (!reqId) {
    reqId = `wf-act-${crypto.randomUUID()}`;
    wf.actionRetries.set(retryKey, reqId);
  }
  wf.busyAction = reqId;
  renderWorkflowWorkspace();
  try {
    const result = restarting
      ? await api.startWorkflowRun(cid, {request_id: reqId, restart_from: run.id, entry_id: entryId ?? null})
      : await api.workflowRunAction(cid, run.id, { ...base, request_id: reqId });
    if (wf.busyAction !== reqId) return;
    if (actionPayload.action === 'select') wf.actionNote = null;
    if (restarting) {
      observeWorkflow(null, result, true);
      wf.runState = wf.overviewRun = result;
      wf.selectedRunId = result.id;
      wf.canvasMode = 'run';
    }
    if (actionPayload.action === 'apply_draft') {
      wf.canvasMode = 'run';
      wf.selection = null;
      wf.floatingMenu = null;
    }
    await Promise.all([refreshWorkflowRun(cid, result.id), hooks.onRefreshChat()]);
    if (wf.busyAction !== reqId) return;
    wf.actionRetries.delete(retryKey);
    const labels = {
      pause: '已请求暂停当前步骤',
      apply_draft: `已应用本群流程 v${result.revision}，仍处于暂停状态`,
      resume: '已继续当前步骤',
      followup: result.selection_run_id ? `已交给 @${result.liaison} 选择接续步骤` : `已接续「${result.node_name}」`,
      restart: '已从第一个步骤重新开始',
      select: '已提交人工出口选择',
      retry: '已提交重试',
      merge_only: '已合并到本地，工作流保持暂停',
      hold_merge: '已停止倒计时，等待手动选择',
      restore_merge: actionPayload.choice === 'redesign' ? '已提交恢复初始快照并重新设计的请求' : '已提交回退并继续的请求',
      resolve_merge: actionPayload.choice === 'redesign' ? '已提交恢复初始快照并重新设计的请求' : '已提交代码树选择',
      recheck_merge: '已请求重新核对主目录',
      reconnect: '已接回当前步骤',
      cancel: '已结束当前工作流运行',
    };
    toast(wf.runState?.id === result.id && wf.runState.wait_reason?.code === 'seat_removed'
      ? wf.runState.wait_reason.message : labels[actionPayload.action] || '操作已提交');
    return result;
  } catch (err) {
    if (wf.busyAction !== reqId) return;
    onError?.(err);
    if (err.status === 409) {
      wf.actionRetries.delete(retryKey);
      toast(err.message + '（已刷新最新状态）');
      await Promise.all([refreshWorkflowRun(cid, null), hooks.onRefreshChat()]);
    } else {
      toast('操作失败：' + err.message);
    }
  } finally {
    if (wf.busyAction === reqId) {
      wf.busyAction = false;
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace();
      hooks.onOverviewChanged();
    }
  }
}

export function handleWorkflowFollowup(button) {
  const {wfFollowup: target, flowId, flowEntry} = button.dataset;
  const cid = state.activeChatId;
  const run = wf.overviewRun;
  if (wf.busyAction || state.pendingSend.has(cid)) return;
  if (wf.chatId !== cid || run?.status !== 'completed' || run.id !== Number(flowId) || run.current_entry_id !== Number(flowEntry)) {
    toast('工作流已变化，请刷新后接续');
    return;
  }
  const action = {action:'followup', target};
  // A private or directed draft belongs to its own recipient. Never read or
  // change composer state when restarting a public step.
  if (target === 'current') return submitWorkflowAction(action, run);
  const selected = target === 'node';
  const nodes = run.graph.nodes.map(n => run.nodes[n.id]).filter(n => n && !['start','end'].includes(n.mode));
  const last = run.entries.find(e => e.id === run.current_entry_id);
  const reviews = run.completion?.reviews || [];
  const remaining = [...new Set(reviews.flatMap(r => r.remaining))];
  const unverified = [...new Set(reviews.flatMap(r => r.unverified))];
  const suggestion = [
    remaining.length ? '处理遗留事项\n' + remaining.join('\n') : '',
    unverified.length ? '核验以下事项\n' + unverified.join('\n') : '',
  ].filter(Boolean).join('\n\n');
  openModal(`
    <div class="modal-head">
      <h2 class="modal-title">${selected ? '指定块继续' : '智能接续'}</h2>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form class="modal-body" id="wf-followup-form">
      ${selected ? `<div class="field-group">
        <label class="ins-label" for="wf-followup-node">从哪个块继续</label>
        <select class="input" id="wf-followup-node">${nodes.map(n => `<option value="${escapeHtml(n.id)}"
          ${n.id === last?.node_id ? 'selected' : ''}>${escapeHtml(n.name)} · ${escapeHtml(n.id)}</option>`).join('')}</select>
      </div>` : '<p class="modal-sub">本群对接人会根据你的要求、上次交付和流程图，从本次已完成的步骤中选一个，在群里说明理由后自动继续。选块失败会保留原交付。</p>'}
      <div class="field-group">
        <label class="ins-label" for="wf-followup-text">公开接续要求${selected ? '（可选）' : ''}</label>
        <textarea class="textarea" id="wf-followup-text" rows="4" maxlength="12000" ${selected ? '' : 'required'}
          placeholder="例如，修复剩余问题后再审查">${selected ? '' : escapeHtml(suggestion)}</textarea>
      </div>
    </form>
    <div class="modal-foot"><button type="button" class="btn btn-secondary" data-close-modal>取消</button>
      <button type="submit" class="btn btn-primary" form="wf-followup-form">接续执行</button></div>`, dialog => {
    dialog.querySelectorAll('[data-close-modal]').forEach(b => b.onclick = closeModal);
    const form = dialog.querySelector('form');
    form.onsubmit = async e => {
      e.preventDefault();
      if (state.activeChatId !== cid || wf.busyAction || state.pendingSend.has(cid)) return;
      action.note = form.querySelector('textarea').value.trim();
      if (selected) action.node_id = form.querySelector('select').value;
      const result = await submitWorkflowAction(action, run);
      if (result && form.isConnected) closeModal();
    };
  });
}

// ==================== DISPLAY STATE & CARD SUMMARIES ====================
function positionedGraph(graph) {
  return graph.nodes.some(n => !Number.isFinite(n.position?.x) || !Number.isFinite(n.position?.y))
    ? normalizeGraph(graph) : graph;
}

function activeDisplayGraph() {
  if (wf.canvasMode === 'run' && wf.runState?.graph) {
    const graph = positionedGraph(wf.runState.graph);
    // The server sends the original viewport on every update. Keep local zoom
    // and pan until the run or its applied graph changes.
    if (wf.runView && wf.runView.id === wf.runState.id && wf.runView.revision === wf.runState.revision) {
      graph.viewport = wf.runView.graph.viewport;
    }
    return {
      graph,
      readonly: true,
      effective: wf.runState.effective || {},
      warnings: wf.runState.warnings || [],
      errors: [],
      loopCounts: wf.runState.loop_counts || {},
    };
  }
  return {
    graph: wf.draftGraph,
    readonly: false,
    effective: wf.validation?.effective || {},
    warnings: wf.validation?.warnings || [],
    errors: wf.validation?.errors || [],
    loopCounts: {},
  };
}

function renderEdgesSvgHtml(displayNodes, edges, { errors, loopCounts, selectedEdgeId, readonly, markerId = 'wf-arr', run, layout }) {
  const {byId, geometry} = layout || edgeLayout(displayNodes, edges);
  const errEdges = new Set((errors || []).filter((e) => e.edge_id).map((e) => e.edge_id));
  const taken = new Map();
  for (const e of run?.entries || []) {
    taken.delete(e.node_id);
    if (e.route_state && e.route_state !== 'traversed') continue;
    if (e.edge_id) taken.set(e.node_id, e.edge_id);
  }

  const edgeSvg = edges
    .map((edge) => {
      const src = byId.get(edge.source);
      if (!src) return '';
      const geom = geometry.get(edge);
      const isSel = selectedEdgeId === edge.id;
      const isErr = errEdges.has(edge.id);
      const baseLbl = resolveEdgeLabel(edge, src);
      const hideDefaultLabel = src.kind === 'start' && !edge.label;
      const labelText = hideDefaultLabel
        ? ''
        : geom.isPause
          ? `${baseLbl} · 暂停`
           : edge.max_loops != null
             ? `${baseLbl} (${readonly ? (loopCounts?.[edge.id] || 0) + '/' : '≤'}${edge.max_loops})`
             : baseLbl;
      const charUnits = [...labelText].reduce((s, ch) => s + (ch.charCodeAt(0) > 127 ? 12 : 7), 0);
      const pillW = Math.max(48, charUnits + 20);
      const warnLoop = geom.isLoop && edge.outcome !== 'stage_passed';
      const cls = `wf-edge${warnLoop ? ' is-loop' : ''}${isSel ? ' selected' : ''}${isErr ? ' is-error' : ''}`;
      const isTaken = taken.get(edge.source) === edge.id;
      const isReturn = isTaken && (warnLoop || ['changes_requested','design_conflict'].includes(edge.outcome));
      const suffix = isErr ? '-err' : isSel ? '-sel' : isReturn ? '-warn' : isTaken ? '-taken' : warnLoop ? '-warn' : '';
      const marker = `url(#${markerId}${suffix})`;

      const wps = Array.isArray(edge.waypoints) ? edge.waypoints : [];
      const wpHandles =
        isSel && !readonly
          ? wps
              .map(
                (pt, idx) =>
                  `<circle class="wf-wp-dot" cx="${pt.x}" cy="${pt.y}" r="5.5" data-wf-wp="${escapeHtml(edge.id)}:${idx}"><title>拖动调整折点，双击删除</title></circle>`,
              )
              .join('') +
            (wps.length < 8
              ? `<g class="wf-wp-add" data-wf-wp-add="${escapeHtml(edge.id)}" data-wx="${Math.round(geom.mx)}" data-wy="${Math.round(
                  geom.my + (labelText ? 22 : 0),
                )}"><circle cx="${Math.round(geom.mx)}" cy="${Math.round(geom.my + (labelText ? 22 : 0))}" r="8" /><text x="${Math.round(
                  geom.mx,
                )}" y="${Math.round(geom.my + (labelText ? 25.5 : 3.5))}" text-anchor="middle">＋</text><title>点击添加路径折点</title></g>`
              : '')
          : '';

      return `
        <g class="${cls}" data-wf-edge="${escapeHtml(edge.id)}" ${isTaken ? `data-wf-taken="${escapeHtml(edge.id)}"` : ''}${isReturn ? ' data-return' : ''}${geom.isPause ? ' data-pause' : ''}>
          ${edge.condition ? `<title>${escapeHtml(edge.condition)}</title>` : ''}
          <path class="wf-edge-hit" d="${geom.d}" fill="none" />
          <path class="wf-edge-path" d="${geom.d}" fill="none" marker-end="${geom.isPause ? 'none' : marker}" />
          ${
            labelText
              ? `<rect class="wf-edge-pill" x="${geom.mx - pillW / 2}" y="${geom.my - 11}" width="${pillW}" height="22" rx="11" />
                 <text class="wf-edge-label" x="${geom.mx}" y="${geom.my + 4}" text-anchor="middle">${escapeHtml(labelText)}</text>`
              : ''
          }
          ${wpHandles}
        </g>
      `;
    })
    .join('');

  return `
      <defs>
        <marker id="${markerId}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--text-muted)" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="${markerId}-sel" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--gemini)" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="${markerId}-taken" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--ok)" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="${markerId}-warn" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--warn)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
        <marker id="${markerId}-err" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--err)" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" />
        </marker>
      </defs>
      ${edgeSvg}
  `;
}

// ==================== RUN DOCK (HUMAN-READABLE SNAPSHOT ENTRIES) ====================
function snapshotNumbers(entry, full = false) {
  const review = entry.merge_review;
  return [['初始快照', review?.base || entry.base_commit], ['检测时主目录', review?.current], ['写回', entry.merge_commit]]
    .filter(([, id]) => id).map(([label, id]) =>
      `<span class="wf-snapshot" title="${escapeHtml(id)}">${label} <code>#${escapeHtml(full ? id : id.slice(0,10))}</code></span>`
    ).join('');
}

function mergeReviewButton(run, entry, label = entry.merge_review?.can_restore ? 'Git 树与回退' : 'Git 树') {
  return `<button type="button" class="btn ${pendingMerge(run) && entry.id === run.current_entry_id ? 'btn-primary' : 'btn-secondary'} btn-xs"
    data-wf-merge-review="${escapeHtml(entry.merge_review.key || '')}" data-flow-id="${run.id}" data-flow-entry="${entry.id}"
    ${wf.busyAction ? 'disabled' : ''}>${label}</button>`;
}

function gitTreeButton(run) {
  const entry = run.entries?.findLast(e => e.merge_review?.can_restore) ||
    run.entries?.findLast(e => e.merge_review?.base);
  return entry && !pendingMerge(run) ? mergeReviewButton(run, entry) : '';
}

function mergeGitTree(entry, selectable, restore) {
  const r = entry.merge_review;
  const base = r.base || entry.base_commit;
  const versions = [
    ['left', r.left_label || '左侧代码树', r.left],
    ['right', r.right_label || '右侧代码树', r.right],
  ].filter(([, , hash]) => hash);
  const tip = hash => hash ? `<code title="${escapeHtml(hash)}">#${escapeHtml(hash.slice(0,10))}</code>` : '';
  const workers = [...new Map((entry.tasks?.length ? entry.tasks : r.source_tips || []).filter(t => t.tip && (!t.status || t.status === 'succeeded'))
    .map(t => [t.participant_id, t.tip]))];
  const seats = workers.length ? `<div class="wf-git-seats">${workers.map(([seat, hash]) =>
    `<span>@${escapeHtml(seat)} ${tip(hash)}</span>`).join('')}</div>` : '';
  const card = (id, name, hash, hint, pick, selected = false) => {
    const tag = pick ? 'label' : 'div';
    return `<${tag} class="wf-merge-option wf-git-node${selected ? ' adopted' : ''}">
      ${pick ? `<input type="radio" name="tree" value="${id}" required>` : ''}
      <span><strong>${escapeHtml(name)}</strong>${tip(hash)}${hint ? `<small>${escapeHtml(hint)}</small>` : ''}</span>
    </${tag}>`;
  };
  const branches = versions.map(([id, label, hash]) => {
    const selected = r.choice === id;
    const detail = selected ? r.auto_applied ? '超时自动采用' : '已采用' :
      r.state === 'decision' && r.deadline_ms && r.auto_choice === id ? '超时默认采用' : '';
    return `<div class="wf-git-branch">
      ${id === 'right' && r.kind === 'external' ? seats : ''}
      ${card(id, label, hash, detail, selectable, selected)}
    </div>`;
  }).join('');
  const merged = entry.merge_commit || r.merged;
  const canPickMerged = restore && r.merged && !versions.some(([, , hash]) => hash === r.merged);
  const backup = r.backup && r.backup_branch && ![base, r.left, r.right, r.merged, merged].includes(r.backup);
  const rows = [
    ['初始快照', base], ['检测时主目录', r.current], ...versions.map(([id, label, hash]) => [label, hash, r[id + '_branch']]),
    ['合并结果', r.merged], ['写回', entry.merge_commit], ['回退前备份', r.backup, r.backup_branch],
  ].filter(([, hash]) => hash);
  const status = {working:'席位实现中', reviewing:'合并核对中', decision:'等待选择', error:'合并核对暂停', redesign:'已返回初始快照'};
  return `<section class="wf-git-tree" aria-label="Git 树，从上到下查看各版本">
      ${card('redesign', selectable ? '回到初始快照，重新设计' : '初始快照', base, '', selectable && !!base)}
      ${branches ? `<div class="wf-git-fork">${branches}</div>` : seats}
      <div class="wf-git-outcome">
        ${merged ? card('merged', canPickMerged && r.merged === merged ? '合并版本' : '写回结果', merged,
          r.auto_applied ? '超时自动采用工作台版本' : '', canPickMerged && r.merged === merged, true)
          : `<span>${status[r.state] || '尚未写回'}</span>`}
      </div>
      ${canPickMerged && r.merged !== merged ? card('merged', '原合并版本', r.merged, '', true) : ''}
      ${backup ? card('backup', '回退前的主目录', r.backup, '已备份', restore) : ''}
      ${branches && r.kind !== 'external' && seats ? `<div class="wf-git-workers">席位提交${seats}</div>` : ''}
    </section>
    <details class="wf-merge-files"><summary>分支与完整快照编号</summary>
      ${rows.map(([name, hash, branch]) => `<div>${escapeHtml(name)}<code>${escapeHtml(branch || '')} #${escapeHtml(hash)}</code></div>`).join('')}
    </details>`;
}

function mergeFiles(label, files) {
  if (!files?.length) return '';
  return `<details class="wf-merge-files"><summary>${label}（${files.length}）</summary>
    ${files.map(path => `<code>${escapeHtml(path)}</code>`).join('')}</details>`;
}

export function openWorkflowMergeReview(button) {
  const cid = state.activeChatId;
  const {flowId, flowEntry, wfMergeReview} = button.dataset;
  const run = [wf.overviewRun, wf.runState].find(r => r?.id === Number(flowId));
  const entry = run?.entries?.find(e => e.id === Number(flowEntry));
  const review = entry?.merge_review;
  if (!cid || cid !== wf.chatId || wf.busyAction) return;
  if (!review || (wfMergeReview && wfMergeReview !== review.key)) {
    void refreshWorkflowRun(cid);
    toast('合并状态已变化，请刷新后重新查看');
    return;
  }
  const {key} = review;
  const currentEntryId = run.current_entry_id;
  const pending = entry.id === currentEntryId && pendingMerge(run) && review.state !== 'reviewing' && key;
  const decision = pending && review.state === 'decision';
  const timed = decision && review.auto_choice && review.deadline_ms;
  const restore = review.can_restore && key && wf.overviewRun?.id === run.id && !pendingMerge(run) &&
    ['completed','waiting_human'].includes(run.status);
  const selectable = decision || restore;
  const kind = {start:'实现前发现主目录变化', external:'主目录与并行实现', seats:'并行席位之间的修改'}[review.kind] || '并行实现';
  const warning = restore
    ? '回退会先备份当前主目录，再按所选整棵树覆盖或删除文件，从本块继续。重新设计会回到上一次讨论，没有讨论则重跑本块。'
    : review.kind === 'seats'
    ? '选择后只采用这一侧的整棵代码树，再合入其余席位的成果并核对主目录。另一侧的修改仍保留在分支中。'
    : '选择后会按整棵代码树更新主目录，覆盖不同的文件，并删除所选树中没有的项目文件。另一侧的修改仍保留在分支中。';
  const countdown = pending && mergeCountdownHtml(review);
  const visits = run.entries.filter(e => e.merge_review?.base);
  openModal(`
    <div class="modal-head">
      <div><h2 class="modal-title">Git 树 · ${decision ? '合并冲突，选择如何继续' : restore ? '回退并继续' : '合并说明'}</h2>
        <p class="modal-sub">${escapeHtml(entry.node_name || run.nodes?.[entry.node_id]?.name || entry.node_id)} · ${kind} · 执行 #${entry.id}${review.restored_from ? ' · 从执行 #' + escapeHtml(String(review.restored_from)) + ' 回退' : ''}</p></div>
      ${!pendingMerge(run) && visits.length > 1 ? `<select class="select" id="wf-merge-visit" aria-label="查看不同执行的 Git 树">
        ${visits.map(e => `<option value="${e.id}" ${e.id === entry.id ? 'selected' : ''}>执行 #${e.id} · ${escapeHtml(e.node_name || e.node_id)}${e.merge_review.restored_from ? ' · 回退' : e.merge_review.auto_applied ? ' · 超时自动采用' : ''}</option>`).join('')}
      </select>` : ''}
      <button type="button" class="icon-btn" aria-label="关闭" data-close-modal>✕</button>
    </div>
    ${countdown ? `<div class="wf-merge-timer-row">${countdown}
      ${timed ? '<button type="button" class="btn btn-secondary btn-xs" id="wf-merge-hold">停止倒计时</button>' : ''}</div>` : ''}
    <form class="modal-body" id="wf-merge-form" data-flow-id="${run.id}" data-flow-entry="${entry.id}"
      data-review-state="${escapeHtml(review.state)}" ${timed ? `data-merge-timed="${escapeHtml(key)}"` : ''}>
      ${!restore && run.status === 'running' && review.state === 'published' ?
        '<div class="wf-merge-box">工作流运行中。暂停并等待当前写入退出后，可在 Git 树中选择回退。</div>' : ''}
      ${review.explanation || review.task_id || entry.error ? `
      <div class="wf-merge-report"><strong>合并 Agent · @${escapeHtml(review.agent)}</strong>${review.task_id ? ` · 派发 #${escapeHtml(review.task_id)}` : ''}
        <div>${escapeHtml(review.explanation || entry.error || '暂无合并说明。')}</div></div>` : ''}
      ${mergeGitTree(entry, selectable, restore)}
      ${mergeFiles('冲突文件', review.conflicts)}${mergeFiles('涉及文件', review.files)}
      ${selectable ? `<div class="wf-merge-box">${warning}${decision ? ' 重新设计会恢复初始快照并回到上次讨论，若没有讨论则重跑本块。' : ''}</div>` : ''}
      ${pending ? `<label class="wf-merge-option"><input type="radio" name="tree" value="recheck" required>
        <span><strong>重新核对主目录</strong>重新比较最新快照，必要时再次派发合并 Agent。合并成功后会写回项目并继续。</span></label>` : ''}
      <div id="wf-merge-error" class="form-error" role="alert" hidden></div>
    </form>
    <div class="modal-foot">
      <button type="button" class="btn btn-secondary" data-close-modal>${timed ? '关闭并继续计时' : pending ? '稍后处理' : '关闭'}</button>
      ${pending || restore ? '<button type="submit" class="btn btn-primary" form="wf-merge-form" id="wf-merge-confirm" disabled>确认选择</button>' : ''}
    </div>`, dialog => {
    dialog.querySelectorAll('[data-close-modal]').forEach(b => b.onclick = closeModal);
    const visit = dialog.querySelector('#wf-merge-visit');
    if (visit) visit.onchange = () => openWorkflowMergeReview({dataset:{flowId, flowEntry:visit.value}});
    if (!pending && !restore) return;
    const form = dialog.querySelector('#wf-merge-form');
    const confirm = dialog.querySelector('#wf-merge-confirm');
    const error = dialog.querySelector('#wf-merge-error');
    const hold = dialog.querySelector('#wf-merge-hold');
    const report = err => {
      error.textContent = err.message;
      error.hidden = false;
      error.scrollIntoView?.({block:'nearest'});
    };
    if (timed && hold) hold.onclick = async () => {
      if (!form.isConnected || state.activeChatId !== cid || wf.busyAction) return;
      hold.disabled = true;
      const result = await submitWorkflowAction({action:'hold_merge', key}, run, report);
      if (result && form.isConnected) openWorkflowMergeReview(button);
      else hold.disabled = false;
    };
    let selected;
    form.onchange = e => {
      selected = e.target.value;
      confirm.textContent = selected === 'redesign' ? '确认恢复并重新设计' : selected === 'recheck' ? '确认重新核对'
        : restore ? '确认回退并继续' : '确认采用并继续';
      confirm.disabled = false;
      error.hidden = true;
    };
    form.onsubmit = async e => {
      e.preventDefault();
      if (!selected || !form.isConnected || state.activeChatId !== cid || wf.busyAction) return;
      confirm.disabled = true;
      const action = restore ? {action:'restore_merge', entry_id:entry.id, current_entry_id:currentEntryId, choice:selected}
        : selected === 'recheck' ? {action:'recheck_merge'} : {action:'resolve_merge',choice:selected};
      const options = dialog.querySelectorAll('input[name="tree"]');
      options.forEach(option => option.disabled = true);
      const result = await submitWorkflowAction({...action,key}, run, report);
      if (result && form.isConnected) closeModal();
      else {
        options.forEach(option => option.disabled = false);
        confirm.disabled = false;
      }
    };
  });
}

export function workflowRouteChoices(run, entry) {
  if (Array.isArray(run.available_routes)) return run.available_routes;
  const node = run.nodes?.[entry?.node_id];
  return (node?.outputs || []).flatMap(outcome => {
    const edges = outputEdges(run.graph, entry.node_id, outcome);
    return (edges.length ? edges : [{}]).map(edge => ({
      edge_id:edge.id, outcome, label:resolveEdgeLabel({...edge, outcome}, node),
      target:edge.target, target_name:run.nodes?.[edge.target]?.name || edge.target || '暂停',
      condition:[node.output_conditions?.[outcome],edge.condition].filter(Boolean).join('；'),
    }));
  });
}

export function workflowRouteRecommendations(entry, choices) {
  const suggestions = (entry.votes || []).map(vote => {
    const route = vote.edge_id && choices.find(c => c.edge_id === vote.edge_id);
    const label = route ? `${route.label} → ${route.target_name}` : vote.outcome === 'refine' ? '继续修订' : '';
    if (!label) return '';
    return `<div class="wf-route-note"><strong>@${escapeHtml(vote.agent)} 建议 ${escapeHtml(label)}</strong> ${escapeHtml(vote.reason || '')}</div>`;
  }).filter(Boolean);
  if (!suggestions.length) return '';
  return `<details class="wf-route-recommendations" ${suggestions.length === 1 ? 'open' : ''}>
    <summary>席位建议（${suggestions.length}）</summary>${suggestions.join('')}</details>`;
}

function requiresRouteSelection(entry, node) {
  if (entry?.route_state === 'limited' || entry?.reviewing || entry?.resume_members?.length) return false;
  return entry?.route_state === 'awaiting_choice' || node?.mode === 'human' ||
    (Array.isArray(entry?.members) && (entry.cursor || 0) >= entry.members.length) ||
    (node?.mode === 'worktree' && Boolean(entry?.merge_commit));
}

function renderRunPanelHtml() {
  const run = wf.runState;
  if (!run) return '';
  const entries = run.entries || [];
  const currentEntry = entries.find((e) => e.id === run.current_entry_id) || entries[entries.length - 1] || null;
  const currentNode = currentEntry ? run.nodes?.[currentEntry.node_id] : null;
  const isStopping = run.status === 'stopping';
  const isRunning = run.status === 'running';
  const isWaiting = run.status === 'waiting_human';
  const reason = isWaiting && run.wait_reason;
  const pending = pendingMerge(run);
  const isCurrentWorktree = currentNode?.mode === 'worktree' && !currentEntry?.reviewing;
  const latestTasks = new Map((currentEntry?.tasks || []).map(t => [t.participant_id, t]));
  const curTasks = (currentEntry?.members || []).map(id => latestTasks.get(id));
  const hasFailedTask = curTasks.some(t => t && ['failed','interrupted','needs_review'].includes(t.status));
  const readyToMerge = isCurrentWorktree && curTasks.length && curTasks.every(t => t?.status === 'succeeded');
  const hasMergeConflict = Boolean(isCurrentWorktree && currentEntry?.merge_worktree && !currentEntry.merge_commit);
  const blockSelectUntilMerged = Boolean(isCurrentWorktree && !currentEntry?.merge_commit);
  const hasRetryableMember = Boolean(
    currentNode &&
      !requiresRouteSelection(currentEntry, currentNode) &&
      currentEntry?.route_state !== 'limited' &&
      (currentEntry?.resume_members || currentEntry?.members)?.length,
  );
  const canProceed = isWaiting && !wf.busyAction;
  const retryBtnLabel = currentEntry?.reviewing ? '重试审查选线' : hasMergeConflict
    ? '重试合并'
    : readyToMerge ? '合并并继续'
    : isCurrentWorktree && hasFailedTask
      ? '仅重试未成功席位'
      : '重试当前步骤';
  const runInputRefs = run.input?.messages || [];
  const deliveriesByRun = new Map();
  for (const d of state.chatData?.attachment_deliveries || []) {
    if (!d.run_id) continue;
    if (!deliveriesByRun.has(d.run_id)) deliveriesByRun.set(d.run_id, []);
    deliveriesByRun.get(d.run_id).push(d);
  }

  const stCls =
    run.status === 'succeeded' || run.status === 'completed'
      ? 'ready'
      : run.status === 'running'
        ? 'blue'
        : isWaiting || isStopping
          ? waitingTone(reason)
          : run.status === 'failed'
            ? 'err'
            : '';

  const curTitle = currentEntry?.node_name || currentNode?.name || currentEntry?.node_id || '';
  const choices = workflowRouteChoices(run, currentEntry);

  const controlsHtml = pending
    ? `<div class="wf-human-box wf-merge-alert" role="status">
        <div class="ins-row">
          <strong>${pending.state === 'decision' ? '合并冲突 · 两个分支已保留' : '合并核对已暂停'} · @${escapeHtml(pending.agent)}</strong>
          <div>${mergeReviewButton(run, currentEntry, pending.state === 'decision' ? '查看说明并选择代码树' : pending.state === 'error' ? '查看说明并重试' : '查看合并详情')}
            <button type="button" class="btn btn-ghost btn-xs" id="wf-act-cancel" ${canProceed ? '' : 'disabled'}>结束流程</button></div>
        </div>
        ${mergeCountdownHtml(pending)}
        <div class="wf-merge-summary">${escapeHtml(pending.explanation || reason?.message || currentEntry.error || '请先核对快照再继续。')}</div>
        <div class="wf-merge-snapshots">${snapshotNumbers(currentEntry)}</div>
      </div>`
    : isStopping
    ? `<div class="wf-stopping-banner">
        <span class="status-dot amber pulse"></span>
        <strong>正在等待原生任务退出…</strong>
        <span>退出确认前已禁用所有推进按钮</span>
      </div>`
    : isRunning && currentEntry
      ? `<div class="wf-run-action-bar">
          <span class="card-actor-role">正在执行：<strong>${escapeHtml(curTitle)}</strong>${
            currentEntry.merge_review?.state === 'reviewing' ? ' · 合并 Agent @' + escapeHtml(currentEntry.merge_review.agent) + ' 正在核对变更' :
              currentEntry.reviewing ? ' · 审查选线 @' + escapeHtml(currentEntry.reviewer) : isCurrentWorktree ? '（Git Worktree 并行）' : ''
          }</span>
        </div>`
      : isWaiting && currentEntry
        ? `<div class="wf-human-box">
            ${reason ? waitReasonHtml(reason) : `<div class="ins-row">
              <strong>等待人工处理 · ${escapeHtml(curTitle)}</strong>
              <span class="card-actor-role">${escapeHtml(run.error || currentEntry.error || '')}</span>
            </div>`}
            ${reason?.code === 'no_reviewer' ? `<div class="ins-row">
              <button type="button" class="btn btn-primary btn-xs" id="wf-fix-reviewer" ${canProceed ? '' : 'disabled'}>调整审查席位</button>
              <span class="card-actor-role">${reason.writers?.length
                ? '上次参与写入：' + reason.writers.map(s => '@' + escapeHtml(s)).join('、') + '。' : ''}已完成的实现和合并会保留。</span>
            </div>` : ''}
            ${
              hasMergeConflict
                ? `<div class="wf-merge-box">
                    <div class="ins-row">
                      <strong>合并暂存目录</strong>
                      <button type="button" class="btn btn-ghost btn-xs" data-wf-copy-path="${escapeHtml(
                        currentEntry.merge_worktree,
                      )}">复制暂存目录</button>
                    </div>
                    <div class="mono wf-eff-meta">${escapeHtml(currentEntry.merge_worktree)}</div>
                    ${reason ? '' : '<div class="card-actor-role">在暂存工作树解决冲突并提交后重试。主目录有改动时，先核对两边的修改。</div>'}
                  </div>`
                : ''
            }
            <div class="wf-select-row">
              ${
                blockSelectUntilMerged
                  ? `<div class="fwd-share-warn" style="font-size:11.5px;padding:6px 9px">${
                      hasMergeConflict
                        ? '重试合并成功后会自动交接。只合并会停在这里，两者都保留已完成的成果。'
                        : readyToMerge ? '当前席位已完成，继续时只合并已有成果。'
                        : hasFailedTask ? '仅重试未成功的席位，保留已完成席位的成果。' : '从当前项目创建本地快照，无需上传。'
                    }</div>`
                  : !reason && currentNode && currentNode.mode !== 'human' && !hasRetryableMember && !currentEntry.route_state
                    ? `<div class="fwd-share-warn" style="font-size:11.5px;padding:6px 9px">当前步骤没有可重试的席位。可在「编辑流程」调整席位并应用到本次运行，或手动选择去向。</div>`
                    : ''
              }
              ${currentEntry.route_state === 'awaiting_choice' ? workflowRouteRecommendations(currentEntry, choices) : ''}
              <input type="text" class="input" id="wf-act-note" maxlength="12000" placeholder="选线理由或交接说明（可选）" ${!canProceed ? 'disabled' : ''} />
              <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
                ${choices.map(route => {
                  const label = route.label || currentNode?.output_labels?.[route.outcome] || route.outcome;
                  const name = route.target_name || route.target || '暂停';
                  const duplicate = choices.some(r => r !== route && r.label === route.label && r.target_name === route.target_name);
                  const suffix = duplicate ? ` (${route.edge_id || route.outcome})` : '';
                  return `<button type="button" class="btn btn-primary btn-xs wf-route-choice" data-wf-select="${escapeHtml(route.outcome)}"
                    data-wf-edge-id="${escapeHtml(route.edge_id || '')}" ${!canProceed || blockSelectUntilMerged ? 'disabled' : ''}>
                    ${escapeHtml(label)} → ${escapeHtml(name + suffix)}
                    ${route.condition ? `<small>${escapeHtml(route.condition)}</small>` : ''}</button>`;
                }).join('')}
                ${
                  hasRetryableMember && isCurrentWorktree
                    ? `<button type="button" class="btn ${hasMergeConflict || blockSelectUntilMerged ? 'btn-primary' : 'btn-secondary'} btn-xs" id="wf-act-retry" ${
                        !canProceed ? 'disabled' : ''
                      }>${escapeHtml(retryBtnLabel)}</button>`
                    : ''
                }
                ${hasMergeConflict && !hasFailedTask && hasRetryableMember
                  ? `<button type="button" class="btn btn-secondary btn-xs" id="wf-act-merge-only" ${!canProceed ? 'disabled' : ''}>只合并，保持暂停</button>` : ''}
                <button type="button" class="btn btn-danger btn-xs" id="wf-act-cancel" ${!canProceed ? 'disabled' : ''}>结束流程</button>
              </div>
            </div>
          </div>`
        : '';

  const entriesHtml = [...entries]
    .reverse()
    .map((ent) => {
      const isCurrent = ent.id === run.current_entry_id;
      const entryReason = isCurrent && ent.status === 'waiting_human' && reason;
      const entNode = run.nodes?.[ent.node_id];
      const mode = ent.mode ?? entNode?.mode;
      const isWt = mode === 'worktree';
      const members = ent.resume_members?.length ? ent.resume_members : ent.members || [];
      const emptyMembers = mode === 'human' ? '人工确认'
        : mode === 'review_panel' && !ent.task_id ? '该次未派发审查' : '无可用席位';
      const stepLabel = ent.node_name || entNode?.name || ent.node_id;
      const chosen = ent.edge_id && run.graph?.edges?.find(e => e.id === ent.edge_id && e.source === ent.node_id);
      const targetId = ent.target_node_id || chosen?.target;
      const destination = ent.target_node_name || run.nodes?.[targetId]?.name || targetId;
      const outLbl = ent.outcome_label || chosen?.label || entNode?.output_labels?.[ent.outcome] || BUILTIN_OUTPUT_LABELS[ent.outcome] || ent.outcome;
      const tasksHtml =
        isWt && Array.isArray(ent.tasks) && ent.tasks.length
          ? `<div class="wf-tasks-list">
              <div class="ins-row">
                <span class="ins-label">并行席位进度（${ent.tasks.filter((t) => t.status === 'succeeded').length}/${
                  (ent.members || []).length || ent.tasks.length
                }）</span>
              </div>
              ${ent.tasks
                .map((t) => {
                  const tBadge =
                    t.status === 'succeeded'
                      ? 'ready'
                      : t.status === 'running' || t.status === 'queued'
                        ? 'blue'
                        : t.status === 'stopping' || t.status === 'needs_review' || t.status === 'interrupted'
                          ? 'warn'
                          : t.status === 'failed'
                            ? 'err'
                            : '';
                  return `<div class="wf-task-row">
                    <div class="ins-row">
                      <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                        <span class="mono" style="font-size:11px;color:var(--text-muted)">#${t.id}</span>
                        <strong>@${escapeHtml(t.participant_id)}</strong>
                        ${ent.members?.length && !ent.members.includes(t.participant_id) ? '<span class="pill">已移出本块</span>' : ''}
                        <span class="sync-badge ${tBadge}">${escapeHtml(RUN_STATUS_LABELS[t.status] || t.status)}</span>
                        ${t.retry_of ? `<span class="pill">重试 #${t.retry_of}</span>` : ''}
                      </div>
                      ${
                        t.worktree
                          ? `<button type="button" class="link-btn mono" data-wf-copy-path="${escapeHtml(
                              t.worktree,
                            )}" title="${escapeHtml(t.worktree)}">复制工作树</button>`
                          : `<span class="card-actor-role">只读席位</span>`
                      }
                    </div>
                    ${t.worktree ? `<div class="mono wf-eff-meta">${escapeHtml(t.worktree)}</div>` : ''}
                    ${t.error ? `<div class="${t.status === 'failed' ? 'wf-task-err' : 'card-actor-role'}">${escapeHtml(t.error)}</div>` : ''}
                  </div>`;
                })
                .join('')}
              ${
                ent.merge_worktree
                  ? `<div class="wf-merge-inline">
                      <span style="color:var(--warn);font-weight:600">合并暂存工作树：</span>
                      <span class="mono wf-eff-meta">${escapeHtml(ent.merge_worktree)}</span>
                      <button type="button" class="link-btn" data-wf-copy-path="${escapeHtml(ent.merge_worktree)}">复制</button>
                    </div>`
                  : ''
              }
            </div>`
          : '';

      const callsHtml = (ent.calls || []).length
        ? `<div class="wf-calls-list">
            ${ent.calls
              .map((c) => {
                const stBadge =
                  c.status === 'completed'
                    ? 'ready'
                    : c.status === 'started'
                      ? 'warn'
                      : c.status === 'denied' || c.status === 'failed'
                        ? 'err'
                        : '';
                const pathsHtml = (c.paths || [])
                  .map(
                    (p) =>
                      `<a href="#" class="file-ref-link mono" data-file-path="${escapeHtml(p)}" data-run-id="${c.task_id}">${escapeHtml(
                        p,
                      )}</a>`,
                  )
                  .join(' ');
                return `<div class="wf-call-row">
                  <strong>${escapeHtml(c.name || 'tool')}</strong>
                  <span class="sync-badge ${stBadge}">${escapeHtml(c.status)}${c.reconciled ? '·已核对' : ''}</span>
                  <span class="wf-call-paths">${pathsHtml || escapeHtml(c.call_id || '')}</span>
                </div>`;
              })
              .join('')}
          </div>`
        : '';

      return `<details class="wf-entry-card${isCurrent ? ' is-current' : ''}" ${isCurrent ? 'open' : ''}>
        <summary>
          <span class="wf-entry-head-left">
            <strong>${escapeHtml(stepLabel)}</strong>
            ${ent.revision && ent.revision !== run.revision ? `<span class="pill">v${ent.revision}</span>` : ''}
            ${isWt ? `<span class="wf-mode-badge worktree">并行</span>`
              : mode === 'single' && members.length > 1 ? '<span class="wf-mode-badge single">顺序接力</span>' : ''}
            <span class="sync-badge ${
              ent.status === 'completed' ? 'ready' : ent.status === 'running' ? 'blue' : ent.status === 'waiting_human' ? waitingTone(entryReason) : ''
            }">${escapeHtml(entryReason?.label || RUN_STATUS_LABELS[ent.status] || ent.status)}</span>
            ${outLbl ? `<span class="pill contract" ${ent.edge_id ? `data-wf-chosen="${escapeHtml(ent.edge_id)}"` : ''}>
              ${escapeHtml(outLbl)}${destination ? ` → ${escapeHtml(destination)}` : ''}</span>` : ''}
            ${ent.round_no > 1 ? `<span class="pill round">第 ${ent.round_no} 轮</span>` : ''}
            ${ent.merge_commit ? `<span class="pill mono">合并 ${escapeHtml(String(ent.merge_commit).slice(0, 7))}</span>` : ''}
            ${ent.calls?.length ? `<span class="pill">文件操作 ×${ent.calls.length}</span>` : ''}
          </span>
          <span style="display:flex;gap:6px;align-items:center">
            ${ent.event_id ? `<button type="button" class="link-btn" data-wf-jump-msg="${ent.event_id}">查看发言 #${ent.event_id}</button>` : ''}
          </span>
        </summary>
        <div class="wf-entry-body">
          ${isWt && !(isCurrent && pending) && (ent.base_commit || ent.merge_review || ent.merge_commit)
            ? `<div class="wf-merge-snapshots">${snapshotNumbers(ent)}
                ${ent.merge_review?.agent ? `<span>合并 Agent · @${escapeHtml(ent.merge_review.agent)}</span>` : ''}
                ${ent.merge_review ? mergeReviewButton(run, ent) : ''}
              </div>` : ''}
          ${ent.reviewer ? `<div class="card-actor-role">选线审查人 @${escapeHtml(ent.reviewer)} · 已收 ${ent.receipts?.length || 0} 份回执</div>` : ''}
          ${ent.route_actor && ent.route_actor !== 'user' && ent.route_voters?.length > 1 && entNode?.route_policy !== 'designated' && !(isWt && (!entNode?.route_policy || entNode.route_policy === 'auto'))
            ? `<div class="card-actor-role">同意该去向 · ${escapeHtml(ent.route_voters.join("、"))}</div>`
            : ent.route_actor ? `<div class="card-actor-role">选线人 · ${ent.route_actor === 'user' ? '你' : escapeHtml(ent.route_actor)}</div>` : ''}
          ${ent.route_reason ? `<div class="wf-route-note"><strong>选线理由</strong> ${escapeHtml(ent.route_reason)}</div>` : ''}
          ${ent.handoff && ent.handoff !== ent.route_reason ? `<div class="wf-route-note"><strong>交接说明</strong> ${escapeHtml(ent.handoff)}</div>` : ''}
          <div class="card-actor-role">${ent.resume_members?.length ? '继续后审查' : '成员'}：${members.map(m => '@' + escapeHtml(m)).join('、') || emptyMembers}${
            ent.corrections ? ` · 纠偏 ×${ent.corrections}` : ''
          }</div>
          ${
            ent.task_id && deliveriesByRun.get(ent.task_id)?.length
              ? `<div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                  <span class="card-actor-role">资料附件：</span>
                  ${deliveriesByRun
                    .get(ent.task_id)
                    .map((d) => {
                      const [lbl, cls] = DELIVERY_STATUS_META[d.status] || [d.status, ''];
                      return `<span class="pill ${cls}" title="${escapeHtml(d.error || d.detail || '')}">@${escapeHtml(d.participant_id)}: ${escapeHtml(lbl)}</span>`;
                    })
                    .join('')}
                </div>`
              : ''
          }
          ${ent.error && !entryReason && !(ent.status === 'waiting_human' && (ent.route_state || entNode?.mode === 'human'))
            ? `<div class="${ent.status === 'cancelled' ? 'card-actor-role' : 'form-error'}" style="padding:5px 8px;font-size:11.5px">${escapeHtml(ent.error)}</div>` : ''}
          ${tasksHtml}
          ${callsHtml}
          ${
            ent.result
              ? `<div class="md-body wf-entry-result">${renderMarkdown(cleanStreamText(ent.result).slice(0, 1000))}</div>`
              : ''
          }
        </div>
      </details>`;
    })
    .join('');

  return `
    <div class="wf-run-dock${wf.runDockCollapsed ? ' collapsed' : ''}">
      <div class="wf-run-dock-head">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <strong>工作流 #${run.workflow_id ?? wf.runs.at(-1)?.id ?? run.id}</strong>
          ${workflowTimeHtml(run.timing)}
          <span class="pill">${run.temporary ? '仅本次运行' : `本次运行 v${run.revision}`}</span>
          <span class="sync-badge ${stCls}">${escapeHtml(reason?.label || RUN_STATUS_LABELS[run.status] || run.status)}</span>
          <span class="card-actor-role">${entries.length} 条执行记录</span>
          ${
            runInputRefs.length
              ? `<span class="card-actor-role">引用 ${runInputRefs
                  .map((m) => `<button type="button" class="link-btn mono" data-wf-jump-msg="${m.id}">#${m.id}</button>`)
                  .join(' ')}</span>`
              : ''
          }
        </div>
        <div style="display:flex;gap:6px;align-items:center">
          ${gitTreeButton(run)}
          <button type="button" class="btn btn-ghost btn-xs" id="wf-refresh-run">刷新</button>
          <button type="button" class="btn btn-ghost btn-xs" id="wf-toggle-dock">${wf.runDockCollapsed ? '展开 ▴' : '收起 ▾'}</button>
        </div>
      </div>
      ${controlsHtml}
      ${wf.runDockCollapsed ? '' : `<div class="wf-entries-list">${entriesHtml || '<div class="card-actor-role">等待首步启动…</div>'}</div>`}
    </div>
  `;
}

// ==================== CONTEXTUAL RIGHT DRAWER (ONLY WHEN SELECTED) ====================
function renderRightDrawerHtml(display) {
  if (!wf.selection) return '';
  const participants = state.chatData?.participants || [];
  const participantsById = new Map(participants.map((p) => [p.id, p]));
  const { graph, readonly, effective, warnings, errors } = display;

  if (wf.selection.type === 'node') {
    const raw = graph.nodes.find((n) => n.id === wf.selection.id);
    if (!raw) return '';
    const node = readonly ? resolveDisplayNode({route_policy:'auto', ...wf.runState.nodes[raw.id]}, null) : resolveDisplayNode(raw, wf.modulesById);
    const isStep = node.kind === 'step';
    const canWrite = Object.hasOwn(EXECUTION_MODES, node.mode);
    const numberSeats = node.mode !== 'single' || node.agents.length > 1;
    const nodeErrors = errors.filter((e) => e.node_id === node.id);
    const generalNodeErrors = nodeErrors.filter((e) => !e.agent || !node.agents.includes(e.agent));
    const nodeWarnings = warnings.filter((w) => w.node_id === node.id);
    const effGroup = effective[node.id] || null;
    const reqParams = raw.parameters || {};
    const otherNodes = graph.nodes.filter((n) => n.id !== node.id && (n.kind || 'step') === 'step');
    const missingModErr = nodeErrors.find((e) => e.code === 'missing_module');
    const joined = new Set(participants.map(p => p.project_agent_id || p.agent_id));
    const available = readonly ? [] : state.agents.filter(agent => !joined.has(agent.id));
    const missingSeats = node.agents.filter(sid => !participantsById.has(sid));

    const seatCardsHtml = (() => {
      if (node.mode === 'human') return '';
      if (!node.agents.length) {
        return `<div class="card-actor-role" style="font-size:11.5px">请先在上方勾选至少一个席位${
          canWrite ? '，多选后可切换顺序接力或并行实现。' : '。'
        }</div>`;
      }
      return `<div class="wf-seat-cards">
        ${node.agents
          .map((sid, idx) => {
            const p = participantsById.get(sid);
            const info = effGroup?.[sid] || null;
            const identity = seatIdentity(p || { id: sid }, reqParams.model || info?.model);
            const ov = node.agent_overrides?.[sid] || {};
            const hasTask = Boolean(ov.task && String(ov.task).trim());
            const expandKey = `${node.id}:${sid}`;
            const isOpen = wf.expandedSeats.has(expandKey);
            const seatErrs = nodeErrors.filter((e) => e.agent === sid);
            const seatWarns = nodeWarnings.filter((w) => w.agent === sid);
            return `<div class="wf-seat-card${isOpen ? ' is-open' : ''}${seatErrs.length ? ' is-error' : ''}">
              <button type="button" class="wf-seat-card-head" data-wfi-expand-seat="${escapeHtml(sid)}">
                <span class="wf-seat-card-title">
                  ${numberSeats ? `<span class="mono" style="color:var(--text-muted)">${idx + 1}.</span>` : ''}
                  <strong>${escapeHtml(identity.title)}</strong>
                  <span class="card-actor-role">${escapeHtml(identity.modelName)}</span>
                  ${ov.role_card ? '<span class="wf-source-pill">含角色卡</span>' : ''}
                  ${hasTask ? `<span class="wf-source-pill is-task">含分工</span>` : ''}
                </span>
                <span class="wf-seat-card-right">
                  <span class="wf-seat-chev">${isOpen ? '▾' : '▸'}</span>
                </span>
              </button>
              ${
                seatErrs.length
                  ? `<div class="wf-seat-inline-err">${seatErrs
                      .map((err) => `<div>✕ ${escapeHtml(err.message)}</div>`)
                      .join('')}</div>`
                  : ''
              }
              ${
                seatWarns.length
                  ? `<div class="wf-seat-inline-warn">${seatWarns.map((w) => `⚠ ${escapeHtml(w.message)}`).join('<br>')}</div>`
                  : ''
              }
              ${
                isOpen
                  ? `<div class="wf-seat-card-body">
                      <label class="field-group">
                        <span class="ins-label">阶段角色卡</span>
                        <textarea class="textarea" rows="2" maxlength="16000" data-wfi-seat-role="${escapeHtml(sid)}" ${readonly ? 'readonly' : ''} placeholder="例如：审查接口兼容性，逐项说明依据">${escapeHtml(ov.role_card || '')}</textarea>
                      </label>
                      ${readonly && ['running','waiting_human','stopping'].includes(wf.runState.status)
                        ? `<button type="button" class="link-btn" data-wfi-edit-role="${escapeHtml(sid)}">修改本次运行角色卡</button>` : ''}
                      <div class="field-group">
                        <span class="card-actor-role">本席位分工（可选，仅在当前块生效）</span>
                        <textarea class="textarea" rows="2" data-wfi-seat-task="${escapeHtml(sid)}" placeholder="例如：仅负责 server/api/ 接口与路由（留空沿用本块公共任务）" ${
                          readonly ? 'disabled' : ''
                        }>${escapeHtml(ov.task || '')}</textarea>
                      </div>
                      ${info?.native_permission_client
                        ? `<button type="button" class="link-btn" data-wfi-native-settings="${escapeHtml(sid)}">原生权限设置</button>`
                        : ''}
                    </div>`
                  : ''
              }
            </div>`;
          })
          .join('')}
      </div>`;
    })();

    return `
      <aside class="wf-right" id="wf-inspector">
        <div class="wf-ins-head">
          <div style="display:flex;align-items:center;gap:6px;min-width:0">
            <strong>${readonly ? '运行快照节点' : isStep ? '步骤设置' : node.kind === 'start' ? '开始节点' : '结束节点'}</strong>
            ${
              isStep
                ? `<span class="wf-mode-badge ${escapeHtml(node.mode)}">${escapeHtml(modeLabel(node))}</span>`
                : ''
            }
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            ${!readonly ? `<button type="button" class="link-btn" style="color:var(--err)" id="wfi-del-node">删除</button>` : ''}
            <button type="button" class="icon-btn" id="wfi-close" title="收起面板">✕</button>
          </div>
        </div>

        ${
          generalNodeErrors.length
            ? `<div class="wf-err-stack">
                ${generalNodeErrors
                  .map((err) => {
                    const fixBtn = err.code === 'missing_module' && !readonly
                      ? '<button type="button" class="btn btn-primary btn-xs" id="wfi-to-free">转为自由步骤</button>' : '';
                    return `<div class="form-error wf-err-item">
                      <div>${escapeHtml(err.message)}</div>
                      ${fixBtn}
                    </div>`;
                  })
                  .join('')}
              </div>`
            : ''
        }

        <div class="wf-ins-section">
          <div class="field-group">
            <label class="ins-label" for="wfi-name">显示名称</label>
            <input id="wfi-name" class="input" type="text" maxlength="60" value="${escapeHtml(node.name)}" placeholder="输入中文步骤名称" ${
              readonly ? 'disabled' : ''
            } />
          </div>
          ${canWrite && node.agents.length > 1 ? `
            <div class="field-group">
              <div class="ins-row">
                <span class="ins-label">执行方式</span>
                ${readonly ? `<button type="button" class="link-btn" data-edit-execution="${escapeHtml(node.id)}">编辑执行方式</button>` : ''}
              </div>
              <div class="segmented" role="group" aria-label="执行方式">
                ${Object.entries(EXECUTION_MODES).map(([mode, label]) =>
                  `<button type="button" class="seg-btn${node.mode === mode ? ' active' : ''}" data-wfi-execution="${mode}" aria-pressed="${node.mode === mode}" ${readonly ? 'disabled' : ''}>${label}</button>`
                ).join('')}
              </div>
              <div class="card-actor-role">${node.mode === 'single'
                ? '按席位编号依次执行，下一席接收前序回执，在同一项目目录接手。'
                : '各席在独立的 Git 工作树同时执行，完成后合并。'}</div>
              ${!readonly && node.id === lockedParallelStep(getActiveWorkflowRun())
                ? '<div class="fwd-share-warn">当前块已创建并行工作树，继续本轮仍按并行执行。接力设置供新运行使用。</div>' : ''}
            </div>
          ` : ''}
          ${
            isStep
              ? `<div class="field-group">
                  <label class="ins-label" for="wfi-task">${canWrite && numberSeats ? '本块公共任务' : '步骤任务'}</label>
                  <textarea id="wfi-task" class="textarea" rows="2" placeholder="${
                    canWrite && numberSeats
                      ? '说明本块整体目标，各席位可在下方展开填写各自细分分工…'
                      : '说明这一步要做什么、交付什么…'
                  }"${readonly ? ' disabled' : ''}>${escapeHtml(node.task || '')}</textarea>
                  ${node.mode === 'round_robin' ? roundLimitField('wfi-rounds', node.max_rounds, 100, readonly) : ''}
                </div>`
              : ''
          }
        </div>

        ${
          isStep
            ? `
          ${
            node.mode !== 'human'
              ? `<div class="wf-ins-section">
                  <div class="ins-row">
                    <span class="ins-label">${readonly ? '配置席位（运行记录只读）' : '执行席位（可多选，按顺序）'}</span>
                    ${!readonly ? '<button type="button" class="link-btn" id="wfi-add-chat-seat">＋ 新增席位</button>'
                      : node.mode === 'review_panel' ? `<button type="button" class="link-btn" data-edit-reviewer="${escapeHtml(node.id)}">编辑审查席位</button>` : ''}
                  </div>
                  <div class="wf-seat-picker">
                    ${missingSeats.map(sid => readonly
                      ? `<span class="wf-seat-chip missing">@${escapeHtml(sid)} 已离群</span>`
                      : `<button type="button" class="wf-seat-chip missing" data-wfi-remove-missing="${escapeHtml(sid)}">${node.agents.indexOf(sid) + 1}. @${escapeHtml(sid)} 已离群 · 从本块移除 ×</button>`
                    ).join('')}
                    ${
                      participants.length
                        ? participants
                            .map((p) => {
                              const idx = node.agents.indexOf(p.id);
                              const active = idx >= 0;
                              return `<button type="button" class="wf-seat-chip${active ? ' active' : ''}" data-wfi-toggle-seat="${escapeHtml(
                                p.id,
                              )}" aria-pressed="${active}" ${readonly ? 'disabled' : ''}>${active && numberSeats ? `<span class="mono">${idx + 1}.</span>` : ''}${actorBadgeHtml(p, 'xs')}${escapeHtml(seatIdentity(p).title)}</button>`;
                            })
                            .join('')
                        : `<span class="card-actor-role">当前群暂无席位，请先添加席位</span>`
                    }
                  </div>
                  ${mergeAgentPicker(node, 'wfi', readonly)}
                  ${available.length ? `<div class="card-actor-role">添加到群聊和当前步骤</div>
                    <div class="wf-seat-picker">${available.map(a =>
                      `<button type="button" class="wf-seat-chip" data-wfi-join-agent="${escapeHtml(a.id)}">＋ ${escapeHtml(agentLabel(a))}</button>`,
                    ).join('')}</div>` : ''}
                  ${seatCardsHtml}
                </div>`
              : `<div class="wf-ins-section"><div class="card-actor-role">人工确认步骤不调用模型或读写文件，到达本步后会暂停等待你选择出口。</div></div>`
          }

          ${node.mode === 'review_panel' && !readonly && ['running','stopping','waiting_human'].includes(wf.runState?.status)
              ? `<div class="wf-wt-hint">上方席位负责评审，下方审查人负责选线。要让本次运行采用修改，${wf.runState.status === 'waiting_human' ? '' : '先暂停，'}点「设为默认并应用」，再点「继续」。</div>`
              : ''}
          ${routeEditorHtml(node, {graph, readonly})}

          ${
            !readonly
              ? `<div class="wf-ins-section" style="flex-direction:row;gap:6px;flex-wrap:wrap">
                  <button type="button" class="btn btn-secondary btn-xs" id="wfi-save-as-mod">存为可复用步骤</button>
                  ${
                    raw.module && !missingModErr
                      ? `<button type="button" class="btn btn-ghost btn-xs" id="wfi-to-free">脱离模块改为自由步骤</button>`
                      : ''
                  }
                </div>`
              : ''
          }

          <details class="clean-fold" id="wfi-adv-fold" ${wf.advancedOpen || missingModErr ? 'open' : ''}>
            <summary>高级选项（模式 / 上游输入 / 模型覆盖）</summary>
            <div class="clean-fold-body">
              <div class="form-grid-2">
                <div class="field-group">
                  <span class="card-actor-role">复用步骤模块</span>
                  <select id="wfi-module" class="select" ${readonly ? 'disabled' : ''}>
                    <option value="">自由步骤</option>
                    ${wf.modules
                      .map((m) => `<option value="${escapeHtml(m.id)}" ${raw.module === m.id ? 'selected' : ''}>${escapeHtml(m.name)}</option>`)
                      .join('')}
                  </select>
                </div>
                <div class="field-group">
                  <span class="card-actor-role">执行模式</span>
                  <select id="wfi-mode" class="select" ${readonly ? 'disabled' : ''}>
                    <option value="single" ${node.mode === 'single' ? 'selected' : ''}>单席执行 / 顺序接力</option>
                    <option value="worktree" ${node.mode === 'worktree' ? 'selected' : ''}>并行实现 (Worktree)</option>
                    <option value="round_robin" ${node.mode === 'round_robin' ? 'selected' : ''}>多席讨论</option>
                    <option value="review_panel" ${node.mode === 'review_panel' ? 'selected' : ''}>审查评审</option>
                    <option value="human" ${node.mode === 'human' ? 'selected' : ''}>人工确认门</option>
                  </select>
                </div>
              </div>
              <div class="field-group">
                <span class="card-actor-role">步骤说明覆盖（prompt）</span>
                <textarea id="wfi-prompt" class="textarea" rows="2" placeholder="留空沿用模块默认说明" ${readonly ? 'disabled' : ''}>${escapeHtml(
                  raw.prompt ?? '',
                )}</textarea>
              </div>
              ${
                otherNodes.length
                  ? `<div class="field-group">
                      <span class="card-actor-role">显式带入上游产物</span>
                      <div style="display:flex;gap:8px;flex-wrap:wrap">
                        ${otherNodes
                          .map((o) => {
                            const od = resolveDisplayNode(o, wf.modulesById);
                            return `<label class="clean-check">
                              <input type="checkbox" data-wfi-input="${escapeHtml(o.id)}" ${(node.inputs || []).includes(o.id) ? 'checked' : ''} ${
                                readonly ? 'disabled' : ''
                              } />
                              <span>${escapeHtml(od.name)}</span>
                            </label>`;
                          })
                          .join('')}
                      </div>
                    </div>`
                  : ''
              }
              <div class="field-group">
                <span class="card-actor-role">引用本群公开消息编号（逗号分隔）</span>
                <input id="wfi-msg-refs" class="input mono" type="text" placeholder="如 12, 18" value="${escapeHtml(
                  (raw.message_refs || []).join(', '),
                )}" ${readonly ? 'disabled' : ''} />
              </div>
              <div class="form-grid-2">
                <div class="field-group">
                  <span class="card-actor-role">覆盖模型</span>
                  <input id="wfi-p-model" class="input mono" type="text" placeholder="继承席位" value="${escapeHtml(reqParams.model || '')}" ${
                    readonly ? 'disabled' : ''
                  } />
                </div>
                <div class="field-group">
                  <span class="card-actor-role">覆盖档位</span>
                  <input id="wfi-p-effort" class="input mono" type="text" placeholder="low / high" value="${escapeHtml(reqParams.effort || '')}" ${
                    readonly ? 'disabled' : ''
                  } />
                </div>
              </div>
              <div class="card-actor-role mono" style="font-size:10.5px">节点内部 ID：${escapeHtml(node.id)}</div>
            </div>
          </details>
        `
            : `<div class="card-actor-role">${
                node.kind === 'start' ? '从节点四周圆点拖出连线，指向首个执行步骤。' : '流程到达此处即标记完成。'
              }</div>`
        }
      </aside>
    `;
  }

  if (wf.selection.type === 'edge') {
    const edge = graph.edges.find((e) => e.id === wf.selection.id);
    if (!edge) return '';
    const srcRaw = graph.nodes.find((n) => n.id === edge.source);
    const srcNode = srcRaw ? resolveDisplayNode(readonly ? wf.runState.nodes[edge.source] : srcRaw, readonly ? null : wf.modulesById) : null;
    const edgeErrors = errors.filter((e) => e.edge_id === edge.id);
    const targets = graph.nodes.filter((n) => (n.kind || 'step') !== 'start');

    return `
      <aside class="wf-right" id="wf-inspector">
        <div class="wf-ins-head">
          <strong>${readonly ? '运行快照连线' : '连线设置'}</strong>
          <div style="display:flex;gap:8px;align-items:center">
            ${!readonly ? `<button type="button" class="link-btn" style="color:var(--err)" id="wfi-del-edge">删除</button>` : ''}
            <button type="button" class="icon-btn" id="wfi-close" title="收起面板">✕</button>
          </div>
        </div>
        ${
          edgeErrors.length
            ? `<div class="wf-err-stack">${edgeErrors
                .map(
                  (e) => `<div class="form-error wf-err-item">
                    <div>${escapeHtml(e.message)}</div>
                  </div>`,
                )
                .join('')}</div>`
            : ''
        }
        <div class="wf-ins-section">
          <div class="field-group">
            <label class="ins-label" for="wfi-edge-label">连线显示名称</label>
            <input id="wfi-edge-label" class="input" type="text" maxlength="40" placeholder="${escapeHtml(
              resolveEdgeLabel({ ...edge, label: '' }, srcNode),
            )}" value="${escapeHtml(edge.label || '')}" ${readonly ? 'disabled' : ''} />
            ${srcNode?.kind === 'start' ? '' : `<label class="ins-label" for="wfi-edge-condition">选择这条线的条件</label>
              <textarea class="textarea" id="wfi-edge-condition" rows="2" maxlength="500"
                placeholder="例如：需要修改前端时，交给前端实现" ${readonly ? 'disabled' : ''}>${escapeHtml(edge.condition || '')}</textarea>`}
          </div>
          <div class="field-group">
            ${edge.target && (isLoopEdge(edge) || wouldCreateCycle(graph, edge.source, edge.target)) ? roundLimitField('wfi-loops', edge.max_loops, 1000, readonly,
              edge.outcome === 'stage_passed' ? '最多推进次数' : '最多返工次数') : ''}
            <label class="ins-label" for="wfi-edge-outcome">对应步骤出口</label>
            <select id="wfi-edge-outcome" class="select" ${readonly ? 'disabled' : ''}>
              ${(srcNode?.outputs || [edge.outcome])
                .map(
                  (out) =>
                    `<option value="${escapeHtml(out)}" ${(edge.outcome || 'completed') === out ? 'selected' : ''}>${escapeHtml(
                      srcNode?.output_labels?.[out] || BUILTIN_OUTPUT_LABELS[out] || out,
                    )}</option>`,
                )
                .join('')}
            </select>
          </div>
          <div class="field-group">
            <label class="ins-label" for="wfi-edge-target">指向目标步骤</label>
            <select id="wfi-edge-target" class="select" ${readonly ? 'disabled' : ''}>
              ${srcNode?.kind === 'start' ? '' : `<option value="__pause__" ${edge.target == null ? 'selected' : ''}>⏸ 暂停并等待人工处理</option>`}
              ${targets
                .map((n) => {
                  const dn = resolveDisplayNode(readonly ? wf.runState.nodes[n.id] || n : n, readonly ? null : wf.modulesById);
                  return `<option value="${escapeHtml(n.id)}" ${edge.target === n.id ? 'selected' : ''}>${escapeHtml(dn.name)}</option>`;
                })
                .join('')}
            </select>
          </div>
        </div>
        <details class="clean-fold">
          <summary>连线锚点与折点</summary>
          <div class="clean-fold-body">
            <div class="form-grid-2">
              <div class="field-group">
                <span class="card-actor-role">起点位置</span>
                <select id="wfi-edge-sh" class="select" ${readonly ? 'disabled' : ''}>
                  <option value="">自动</option>
                  ${['right', 'bottom', 'top', 'left']
                    .map((h) => `<option value="${h}" ${edge.source_handle === h ? 'selected' : ''}>${{ top: '上', right: '右', bottom: '下', left: '左' }[h]}</option>`)
                    .join('')}
                </select>
              </div>
              <div class="field-group">
                <span class="card-actor-role">终点位置</span>
                <select id="wfi-edge-th" class="select" ${readonly ? 'disabled' : ''}>
                  <option value="">自动</option>
                  ${['left', 'bottom', 'top', 'right']
                    .map((h) => `<option value="${h}" ${edge.target_handle === h ? 'selected' : ''}>${{ top: '上', right: '右', bottom: '下', left: '左' }[h]}</option>`)
                    .join('')}
                </select>
              </div>
            </div>
            ${
              !readonly && edge.waypoints?.length
                ? `<button type="button" class="btn btn-ghost btn-xs" id="wfi-clear-wp">清除 ${edge.waypoints.length} 个折点</button>`
                : `<div class="card-actor-role">选中连线后可点击线上的「＋」添加折点并拖动绕行。</div>`
            }
          </div>
        </details>
      </aside>
    `;
  }
  return '';
}

// ==================== FLOATING FEISHU WIRE POPOVER ====================
function renderFloatingMenuHtml() {
  const m = wf.floatingMenu;
  if (!m) return '';
  if (m.kind === 'outcome') {
    const graph = wf.draftGraph;
    const src = resolveDisplayNode(graph.nodes.find(n => n.id === m.source), wf.modulesById);
    const targetLabel = id => {
      const target = graph.nodes.find(n => n.id === id);
      return target ? resolveDisplayNode(target, wf.modulesById).name : '暂停';
    };
    return `<div class="wf-float-menu wf-route-menu" style="left:${m.x}px;top:${m.y}px">
      <div class="wf-float-title">连接到「${escapeHtml(targetLabel(m.target))}」</div>
      ${src.kind === 'step' ? '<button type="button" class="wf-float-item accent" data-wf-pick-new-branch>＋ 新建自定义出口</button>' : ''}
      ${src.outputs.map(out => {
        const links = outputEdges(graph, src.id, out);
        const duplicate = links.some(e => e.target === m.target);
        const replaceOnly = links.length && (src.kind === 'start' || links.some(e => e.target == null));
        return `<div class="wf-route-group">
          <button type="button" class="wf-float-item" data-wf-pick-out="${escapeHtml(out)}"
            ${duplicate || replaceOnly ? 'disabled' : ''} title="${escapeHtml(src.output_conditions?.[out] || '')}">
            <strong>${escapeHtml(src.output_labels[out])}</strong>
            <span class="card-actor-role">${duplicate ? '已连接' : replaceOnly ? '仅可改接' : links.length ? '＋ 增加去向' : '连接'}</span>
          </button>
          ${duplicate ? '' : links.map(edge => `<button type="button" class="wf-float-item wf-replace-route"
            data-wf-replace-edge="${escapeHtml(edge.id)}">改接原线 · ${escapeHtml(targetLabel(edge.target))}</button>`).join('')}
        </div>`;
      }).join('')}
    </div>`;
  }
  if (m.kind === 'spawn') {
    const quickMods = ['implement', 'parallel_implement', 'inspect', 'review', 'quick_review', 'discussion', 'approval']
      .map((id) => wf.modulesById.get(id))
      .filter(Boolean);
    return `
      <div class="wf-float-menu" style="left:${m.x}px;top:${m.y}px">
        <div class="wf-float-title">在此处新建并连接</div>
        ${quickMods
          .map(
            (mod) => `<button type="button" class="wf-float-item" data-wf-spawn-mod="${escapeHtml(mod.id)}">
              <span class="wf-mode-dot" style="background:${MODE_ACCENT[mod.mode] || 'var(--text-muted)'}"></span>
              <span>${escapeHtml(mod.name)}</span>
            </button>`,
          )
          .join('')}
        <button type="button" class="wf-float-item" data-wf-spawn-kind="step">▭ 自由步骤</button>
        <button type="button" class="wf-float-item" data-wf-spawn-kind="end">◉ 结束</button>
      </div>
    `;
  }
  return '';
}

// ==================== MAIN RENDERER ====================
export function workflowNodes(graph, run) {
  const members = new Map((run?.entries || [])
    .filter(e => e.revision == null || e.revision === run.revision)
    .map(e => [e.node_id, e.resume_members?.length ? e.resume_members : e.members]));
  return graph.nodes.map(raw => {
    const node = resolveDisplayNode(
      run?.nodes ? { ...raw, ...run.nodes[raw.id], position: raw.position, size: raw.size } : raw, run?.nodes ? null : wf.modulesById,
    );
    const seats = members.get(raw.id);
    // A legacy review can have been routed manually without dispatching any seats.
    if (node.mode === 'review_panel' && !seats?.length) return node;
    return seats ? {...node, agents: seats} : node;
  });
}

export function codeWorkflowOverview() {
  const chat = state.chatData?.chat;
  if (!chat || wf.chatId !== state.activeChatId) return null;
  const lastTask = state.chatData.runs?.findLast(r => r.visibility !== 'private' && !['direct', 'direct_review'].includes(r.role));
  const current = wf.runs.find(r => ['running', 'waiting_human', 'stopping'].includes(r.status));
  const run = wf.overviewRun;
  if (!current && state.stageActions?.start_workflow_revision === wf.draftRevision && wf.savedGraph) {
    return { graph: wf.savedGraph, revision: wf.draftRevision };
  }
  if (current || chat.phase === 'workflow' || lastTask?.workflow_entry_id) {
    if (run && (!current || run.id === current.id)) return run;
    return {loading: true};
  }
  if (lastTask) return null;
  if (run) return run;
  if (wf.draftRevision && wf.savedGraph?.nodes?.length) return { graph: wf.savedGraph, revision: wf.draftRevision };
  return wf.loading ? {loading: true} : null;
}

export function selectOverviewInCanvas() {
  const flow = codeWorkflowOverview();
  if (!flow?.graph) return;
  if (flow.id) {
    ++wf.refreshSerial;
    wf.selectedRunId = flow.id;
    wf.runState = flow;
  }
  wf.canvasMode = flow.id ? 'run' : 'draft';
  wf.selection = null;
}

export function workflowOverviewHtml(run) {
  const graph = positionedGraph(run.graph);
  const nodes = workflowNodes(graph, run);
  if (!nodes.length) return '';
  const layout = edgeLayout(nodes, graph.edges);
  const {minX, minY, maxX, maxY} = graphBounds(nodes, layout);
  const x = minX - 24, y = minY - 24;
  const width = maxX - x + 24, height = maxY - y + 24;
  const edges = renderEdgesSvgHtml(nodes, graph.edges, {readonly:true, run, layout, loopCounts:run.loop_counts || {}, markerId:'overview-arr'});
  const cards = workflowNodeCards(nodes, {readonly:true, run});
  return `<svg class="workflow-overview" aria-label="工作流运行图" viewBox="${x} ${y} ${width} ${height}"
      style="min-width:${Math.round(width * 0.75)}px" width="${width}" height="${height}">
    ${edges}
    <foreignObject x="${x}" y="${y}" width="${width}" height="${height}">
      <div xmlns="http://www.w3.org/1999/xhtml" style="position:relative;left:${-x}px;top:${-y}px">${cards}</div>
    </foreignObject></svg>`;
}

export function workflowPlaybackHtml(run) {
  if (!run?.id) return '';
  if (run.status === 'completed' && state.pendingSend.has(state.activeChatId)) return '';
  const button = (action, label, style, kind = 'play') => `<button type="button" class="btn ${style} btn-xs" data-wf-${kind}="${action}"
    data-flow-id="${run.id}" data-flow-entry="${run.current_entry_id ?? ''}" ${wf.busyAction ? 'disabled' : ''}>${label}</button>`;
  const tree = state.workspaceMode === 'workflow' ? '' : gitTreeButton(run);
  if (run.status === 'running') return tree + button('pause', '暂停', 'btn-danger');
  if (run.status === 'stopping') return '<button type="button" class="btn btn-secondary btn-xs" disabled>正在暂停…</button>';
  const restart = button('restart', '重新开始', 'btn-secondary');
  if (run.status === 'waiting_human') {
    const current = run.entries?.find(e => e.id === run.current_entry_id);
    const pending = pendingMerge(run);
    if (pending?.state === 'reviewing') return button('resume', '继续合并核对', 'btn-primary');
    if (pending) {
      if (state.workspaceMode === 'workflow' && run === wf.runState) return '';
      if (state.workspaceMode === 'chat' && state.stageActions?.wait_reason?.code === 'merge_decision') return '';
      return mergeReviewButton(run, current);
    }
    if (run.wait_reason?.code === 'merge_decision') return '';
    if (!current || requiresRouteSelection(current, run.nodes?.[current.node_id])) return tree + restart;
    const resumeLabel = current.outcome === 'stage_passed' ? '继续下一阶段' : '继续本次返工';
    return tree + button('resume', current.route_state === 'limited' ? resumeLabel : '继续', 'btn-primary') + restart;
  }
  if (run.status === 'completed' && run.current_entry_id) {
    const selection = run.smart_followup;
    if (selection) {
      const seat = escapeHtml(selection.participant_id);
      const stopping = selection.status === 'stopping';
      const label = stopping ? '正在停止选块…' : selection.status === 'queued' ? '等待选块…' : '正在选择接续步骤…';
      return `<span class="pill" role="status">@${seat} · ${label}</span>` + (stopping ? '' :
        `<button type="button" class="btn btn-secondary btn-xs" data-stop-selection="${selection.id}" data-seat="${seat}">停止选块</button>`);
    }
    return tree + button('smart', '智能接续', 'btn-primary', 'followup')
      + button('current', '继续当前块', 'btn-secondary', 'followup')
      + button('node', '指定块继续 ▾', 'btn-secondary', 'followup') + restart;
  }
  return ['completed', 'cancelled'].includes(run.status) ? restart : '';
}

function workflowNodeCards(displayNodes, { readonly, selectedNode, errNodes = new Set(), warnNodes = new Set(), run }) {
  const participantsById = new Map((state.chatData?.participants || []).map(p => [p.id, p]));
  const entries = run?.entries || [];
  const runCurrentNodeId = ['running', 'waiting_human', 'stopping'].includes(run?.status)
    ? entries.find(e => e.id === run.current_entry_id)?.node_id : null;
  const completedNodeIds = new Set(entries.filter(e => e.status === 'completed').map(e => e.node_id));
  const handlesHtml = (nodeId, allowOut = true) =>
    readonly || !allowOut
      ? ''
      : ['top', 'right', 'bottom', 'left']
          .map(
            (side) =>
              `<button type="button" class="wf-handle wf-handle-${side}" data-wf-handle="${escapeHtml(nodeId)}:${side}" title="按住拖动连线"></button>`,
          )
          .join('');

  return displayNodes
    .map((node) => {
      const pos = node.position || { x: 0, y: 0 };
      const isSel = selectedNode === node.id;
      const isErr = errNodes.has(node.id);
      const isWarn = warnNodes.has(node.id);
      const isCurrent = runCurrentNodeId === node.id;
      const reason = isCurrent && run.status === 'waiting_human' && run.wait_reason;
      const isDone = !isCurrent && completedNodeIds.has(node.id);

      if (node.kind === 'start') {
        return `
          <div class="wf-node wf-node-start${isSel ? ' selected' : ''}${isErr ? ' is-error' : ''}" data-wf-node="${escapeHtml(
            node.id,
          )}" style="left:${pos.x}px;top:${pos.y}px">
            <div class="wf-uml-start-circle"></div>
            <div class="wf-node-mini-lbl">${escapeHtml(node.name)}</div>
            ${handlesHtml(node.id, true)}
          </div>
        `;
      }
      if (node.kind === 'end') {
        return `
          <div class="wf-node wf-node-end${isSel ? ' selected' : ''}${isErr ? ' is-error' : ''}" data-wf-node="${escapeHtml(
            node.id,
          )}" style="left:${pos.x}px;top:${pos.y}px">
            <div class="wf-uml-end-circle"><span></span></div>
            <div class="wf-node-mini-lbl">${escapeHtml(node.name)}</div>
          </div>
        `;
      }

      // Keep the frozen roster in history. On the live canvas distinguish departed seats from participants.
      const departed = (!readonly || isCurrent) && Array.isArray(state.chatData?.participants)
        ? node.agents.filter(id => !participantsById.has(id)) : [];
      const seats = departed.length ? node.agents.filter(id => participantsById.has(id)) : node.agents;
      const nativeSeats = seats.filter(hasNativePermissions);
      const visibleSeats = seats.slice(0, 2).map(id =>
        seatIdentity(participantsById.get(id) || {id}, node.parameters?.model));
      const sameClient = visibleSeats[0]?.client === visibleSeats[1]?.client;
      const motionSeats = ids => readonly && node.mode === 'worktree'
        ? ` data-motion-seats="${escapeHtml(JSON.stringify(ids))}"` : '';
      const seatChips =
        node.mode === 'human'
          ? `<span class="wf-card-chip human">人工确认</span>`
          : node.agents.length
            ? visibleSeats
                .map((identity, i) => {
                  const sid = seats[i];
                  const seat = participantsById.get(sid);
                  const caption = seats.length === 1 ? identity.title : sameClient || !identity.client ? '@' + sid : identity.client;
                  return `<span class="wf-card-chip"${motionSeats([sid])} title="${escapeHtml(identity.title + ' · ' + identity.modelName)}">${actorBadgeHtml(seat || sid, 'xs')}<span class="wf-chip-label">${escapeHtml(caption)}</span></span>`;
                })
                .join('') + (seats.length > 2
                  ? `<span class="wf-card-chip"${motionSeats(seats.slice(2))} title="${escapeHtml(seats.slice(2).map(id => seatIdentity(participantsById.get(id) || {id}).title).join('、'))}">+${seats.length - 2}</span>` : '')
                + (departed.length ? `<span class="wf-card-chip missing" title="${escapeHtml(departed.map(id => '@' + id).join('、'))} 已离群，请在编辑流程中移除">已离群 ${departed.length}</span>` : '')
            : `<span class="wf-card-chip missing">待选席位</span>`;

      return `
        <div class="wf-node wf-node-step${isSel ? ' selected' : ''}${isErr ? ' is-error' : ''}${isWarn ? ' is-warn' : ''}${
          isCurrent ? ' is-active-run' : ''
        }${isDone ? ' is-done-run' : ''}" data-wf-node="${escapeHtml(node.id)}"${isCurrent ? ` data-activity="${nodeActivity(run)}"` : ''} style="left:${pos.x}px;top:${pos.y}px;width:${
          node.size?.w || STEP_W
        }px">
          <div class="wf-card-top">
            <span class="wf-mode-dot" style="background:${MODE_ACCENT[node.mode] || 'var(--text-muted)'}" title="${escapeHtml(
              modeLabel(node),
            )}"></span>
            <span class="wf-card-title" title="${escapeHtml(node.name)}">${escapeHtml(node.name)}</span>
            ${isCurrent && run.status === 'running' ? '<span class="wf-running-spinner" role="img" aria-label="运行中"></span>' : ''}
            ${reason ? `<span class="sync-badge ${waitingTone(reason)}" title="${escapeHtml(reason.message || '')}">${escapeHtml(reason.label)}</span>`
              : node.mode === 'worktree' ? '<span class="wf-card-parallel-tag" title="Git Worktree 多席并行实现">并行</span>'
              : node.mode === 'single' && node.agents.length > 1 ? '<span class="wf-card-parallel-tag" title="按席位顺序接力">接力</span>' : ''}
            ${isErr ? '<span class="wf-card-flag err" title="有待处理配置">!</span>' : isWarn ? '<span class="wf-card-flag warn" title="校验提示">⚠</span>' : ''}
          </div>
          <div class="wf-card-meta">
            <div class="wf-node-seats">${seatChips}</div>
            ${node.mode !== 'human' && nativeSeats.length ? `<button type="button" class="wf-access-pill" data-permission-seats="${escapeHtml(JSON.stringify(nativeSeats))}">修改权限</button>` : ''}
          </div>
          ${handlesHtml(node.id, true)}
        </div>
      `;
    })
    .join('');
}

export function renderWorkflowWorkspace({ fromPoll = false } = {}) {
  const root = $('workflow-workspace');
  if (!root || state.workspaceMode !== 'workflow') return;
  if (fromPoll) {
    if (wf.interacting || wf.floatingMenu) return;
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
    if (
      activeEl &&
      root.contains(activeEl) &&
      ['INPUT', 'TEXTAREA', 'SELECT'].includes(activeEl.tagName)
    ) {
      return;
    }
  }

  const chat = state.chatData?.chat;
  if (!chat) {
    root.innerHTML = `<div class="code-empty"><h3>尚未选择群聊</h3><p>请先在左侧选择或创建一个项目群聊，即可设计并运行工作流。</p></div>`;
    return;
  }

  const display = activeDisplayGraph();
  const { graph, readonly, warnings, errors, loopCounts } = display;
  const paused = wf.runState?.status === 'waiting_human' ? wf.runState : null;
  const showApply = paused && !pendingMerge(paused) && (!readonly || (!wf.dirty && wf.draftRevision > paused.revision));
  const versionLabel = readonly && wf.runState
    ? wf.runState.temporary ? '仅本次运行' : `运行 v${wf.runState.revision}${wf.draftRevision > wf.runState.revision ? ' · 本群默认 v' + wf.draftRevision : ''}`
    : wf.dirty ? '当前修改 · 未设为默认' : wf.draftRevision ? `本群默认 v${wf.draftRevision}` : '未设置';
  const displayNodes = workflowNodes(graph, readonly ? wf.runState : null);
  const errNodes = new Set(errors.filter((e) => e.node_id).map((e) => e.node_id));
  const warnNodes = new Set(warnings.filter((w) => w.node_id).map((w) => w.node_id));
  const vp = graph.viewport || { x: 40, y: 40, zoom: 1 };

  // Categorize modules cleanly: common built-ins, scoped directory built-ins, user-saved steps
  const commonBuiltinIds = ['implement', 'parallel_implement', 'discussion', 'inspect', 'review', 'quick_review', 'approval'];
  const scopedBuiltinIds = ['write_frontend', 'write_backend', 'write_fullstack'];
  const commonMods = commonBuiltinIds.map((id) => wf.modulesById.get(id)).filter(Boolean);
  const scopedMods = scopedBuiltinIds.map((id) => wf.modulesById.get(id)).filter(Boolean);
  const customMods = wf.modules.filter((m) => !m.builtin);

  const nodesHtml = workflowNodeCards(displayNodes, {
    readonly, selectedNode: wf.selection?.type === 'node' ? wf.selection.id : null,
    errNodes, warnNodes, run: readonly ? wf.runState : null,
  });

  const diagHtml =
    errors.length || warnings.length || wf.applyNotice
      ? `<div class="wf-diag-bar">
          ${wf.applyNotice ? `<span class="wf-diag-chip info">ℹ ${escapeHtml(wf.applyNotice)}</span>` : ''}
          ${errors
            .map((err) => {
              const targetNode = err.node_id ? displayNodes.find((n) => n.id === err.node_id) : null;
              const prefix = targetNode ? `[${targetNode.name}] ` : '';
              return `<button type="button" class="wf-diag-chip err" data-wf-loc-node="${escapeHtml(
                err.node_id || '',
              )}" data-wf-loc-edge="${escapeHtml(err.edge_id || '')}" data-wf-loc-alias="${escapeHtml(err.alias || '')}">✕ ${escapeHtml(
                prefix + err.message,
              )}</button>`;
            })
            .join('')}
          ${warnings
            .map((w) => {
              const targetNode = w.node_id ? displayNodes.find((n) => n.id === w.node_id) : null;
              return `<button type="button" class="wf-diag-chip warn" data-wf-loc-node="${escapeHtml(w.node_id || '')}">⚠ [${escapeHtml(
                targetNode?.name || w.node_id,
              )}] ${escapeHtml(w.message)}</button>`;
            })
            .join('')}
        </div>`
      : '';

  const renderPaletteRow = (m) => `
    <div class="wf-palette-row" draggable="${readonly ? 'false' : 'true'}" data-wf-drag-mod="${escapeHtml(m.id)}">
      <div class="wf-palette-left" data-wf-add-mod="${escapeHtml(m.id)}" title="拖到画布或点击添加">
        <span class="wf-mode-dot" style="background:${MODE_ACCENT[m.mode] || 'var(--text-muted)'}"></span>
        <span class="wf-palette-name">${escapeHtml(m.name)}</span>
        ${m.customized ? '<span class="wf-mini-tag">已改</span>' : ''}
      </div>
      <button type="button" class="wf-palette-gear" data-wf-edit-mod="${escapeHtml(m.id)}" title="编辑 / 删除 / 恢复默认">⋯</button>
    </div>
  `;

  const hasRight = Boolean(wf.selection);
  const studioCls = `wf-studio${readonly ? ' run-view' : ''}${wf.leftCollapsed ? ' left-collapsed' : ''}${hasRight ? ' has-right' : ''}`;

  const openDetail = root.querySelector('.wf-human-box .wait-reason details[open]')?.textContent;
  root.innerHTML = `
    <div class="wf-topbar">
      <div class="wf-topbar-left">
        <button type="button" class="btn btn-ghost btn-xs" id="wf-toggle-left" title="${wf.leftCollapsed ? '展开步骤栏' : '收起步骤栏'}">${
          wf.leftCollapsed ? '» 步骤' : '«'
        }</button>
        <button type="button" class="wf-title-btn" id="wf-btn-library" title="打开工作流库（切换 / 管理已保存工作流）">
          <span>工作流库</span><span>${escapeHtml(graph.name || '未命名工作流')}</span>
          <span class="wf-ver-tag">${escapeHtml(versionLabel)}</span>
          <span style="color:var(--text-muted)">▾</span>
        </button>
        <button type="button" class="btn btn-ghost btn-xs" id="wf-btn-new" title="自动备份当前流程到工作流库，并新建空白工作流">＋ 新建</button>
        ${
          wf.runState
            ? `<div class="segmented">
                <button type="button" class="seg-btn${wf.canvasMode === 'draft' ? ' active' : ''}" data-wf-mode="draft">编辑流程</button>
                <button type="button" class="seg-btn${wf.canvasMode === 'run' ? ' active' : ''}" data-wf-mode="run">运行记录</button>
              </div>`
            : ''
        }
        ${
          wf.runs.length > 1
            ? `<select id="wf-run-select" class="mini-select">
                ${wf.runs
                  .map(
                    (r, index) =>
                      `<option value="${r.id}" ${r.id === wf.selectedRunId ? 'selected' : ''}>${index === 0 ? '最近' : '历史'} · ${escapeHtml(r.created_at || '')} · ${escapeHtml(
                        (r.temporary ? '仅本次 · ' : '') + (r.wait_reason?.label || RUN_STATUS_LABELS[r.status] || r.status),
                      )}</option>`,
                  )
                  .join('')}
              </select>`
            : ''
        }
        ${
          wf.conflictMsg
            ? `<span class="sync-badge err">${escapeHtml(wf.conflictMsg)}</span><button type="button" class="btn btn-secondary btn-xs" id="wf-btn-reload">${wf.dirty ? '放弃修改并重载' : '重新加载'}</button>`
            : ''
        }
      </div>

      <div class="wf-topbar-right">
        <button type="button" class="btn btn-ghost btn-xs" id="wf-btn-layout" ${readonly ? 'disabled' : ''} title="自动整理节点间距并居中">整理布局</button>
        <button type="button" class="btn btn-secondary btn-xs" id="wf-btn-save" ${readonly ? 'disabled' : ''} title="以后发给全群的新任务将使用这套流程">设为本群默认</button>
        <button type="button" class="btn btn-secondary btn-xs" id="wf-btn-save-lib" title="保存供复用，不更改本群默认流程">存入工作流库</button>
        ${showApply ? `<button type="button" class="btn btn-primary btn-xs" id="wf-btn-apply"
          title="将本群默认流程应用到当前及后续步骤。有修改时先更新本群默认流程，应用后仍暂停"
          ${wf.busyAction || wf.applyingDraft || wf.conflictMsg || (!wf.dirty && wf.draftRevision === paused.revision) ? 'disabled' : ''}>${applyRunLabel(wf.dirty)}</button>` : ''}
        ${workflowPlaybackHtml(getActiveWorkflowRun() || (wf.runState?.id === wf.runs[0]?.id ? wf.runState : null))}
        ${readonly || getActiveWorkflowRun() ? '' : `<button type="button" class="btn btn-ok btn-xs" id="wf-btn-start">${startRunLabel(wf.dirty)}</button>`}
      </div>
    </div>

    <div class="${studioCls}">
      ${
        wf.leftCollapsed
          ? ''
          : `<aside class="wf-left">
              <div class="wf-palette-sec">
                <span class="ins-label">基础节点（拖入画布）</span>
                <div class="wf-quick-kinds">
                  <button type="button" class="btn btn-ghost btn-xs" draggable="${readonly ? 'false' : 'true'}" data-wf-drag-kind="start" data-wf-add-kind="start" ${
                    readonly ? 'disabled' : ''
                  }>● 开始</button>
                  <button type="button" class="btn btn-ghost btn-xs" draggable="${readonly ? 'false' : 'true'}" data-wf-drag-kind="step" data-wf-add-kind="step" ${
                    readonly ? 'disabled' : ''
                  }>▭ 自由步骤</button>
                  <button type="button" class="btn btn-ghost btn-xs" draggable="${readonly ? 'false' : 'true'}" data-wf-drag-kind="end" data-wf-add-kind="end" ${
                    readonly ? 'disabled' : ''
                  }>◉ 结束</button>
                </div>
              </div>

              <div class="wf-palette-sec">
                <span class="ins-label">常用步骤</span>
                <div class="wf-palette-list">${commonMods.map(renderPaletteRow).join('')}</div>
              </div>

              <div class="wf-palette-sec">
                <div class="ins-row">
                  <span class="ins-label">我的步骤 (${customMods.length})</span>
                  <button type="button" class="link-btn" id="wf-new-module">＋ 新建</button>
                </div>
                <div class="wf-palette-list">
                  ${
                    customMods.length
                      ? customMods.map(renderPaletteRow).join('')
                      : `<div class="card-actor-role" style="font-size:11px">拖入「自由步骤」命名后，可一键存为可复用步骤</div>`
                  }
                </div>
              </div>

              ${
                scopedMods.length
                  ? `<details class="clean-fold" id="wf-scoped-fold" ${wf.scopedModsOpen ? 'open' : ''}>
                      <summary>按目录分工（需配别名）</summary>
                      <div class="wf-palette-list" style="margin-top:6px">${scopedMods.map(renderPaletteRow).join('')}</div>
                    </details>`
                  : ''
              }
            </aside>`
      }

      <div class="wf-center">
        <div class="wf-canvas-stage" id="wf-stage">
          ${
            !graph.nodes.length && !readonly
              ? `<div class="wf-empty-overlay">
                  <h3>从模板开始，或直接从左侧拖入步骤</h3>
                  <p>悬停节点四周圆点即可像飞书画板一样拖出连线，选中任意步骤可改中文名并保存复用。</p>
                  <div class="wf-tpl-grid">
                    ${wf.workflows
                      .slice(0, 4)
                      .map(
                        (w) => `<button type="button" class="wf-tpl-card" data-wf-empty-apply="${escapeHtml(w.id)}">
                          <strong>${escapeHtml(w.name)}</strong>
                          <span>${escapeHtml(w.description || `${w.node_count} 个节点`)}</span>
                        </button>`,
                      )
                      .join('')}
                  </div>
                </div>`
              : ''
          }
          ${readonly ? '' : '<div class="wf-canvas-hint">拖拽步骤上画布 · 悬停节点圆点拖线 · 滚轮缩放 · 拖空白处平移</div>'}
          <div class="wf-zoom-bar">
            <button type="button" class="btn btn-ghost btn-xs" id="wf-zoom-out" title="缩小">−</button>
            <span class="mono" style="font-size:11px;min-width:38px;text-align:center">${Math.round(vp.zoom * 100)}%</span>
            <button type="button" class="btn btn-ghost btn-xs" id="wf-zoom-in" title="放大">＋</button>
            <button type="button" class="btn btn-ghost btn-xs" id="wf-zoom-fit" title="适配居中">适配</button>
          </div>
          <div class="wf-stage-world" id="wf-world" style="transform:translate(${vp.x}px, ${vp.y}px) scale(${vp.zoom})">
            <svg id="wf-edges-layer" class="wf-edges-svg" width="3600" height="2400">${renderEdgesSvgHtml(displayNodes, graph.edges, {
              errors,
              loopCounts,
              run: readonly ? wf.runState : null,
              selectedEdgeId: wf.selection?.type === 'edge' ? wf.selection.id : null,
              readonly,
            })}</svg>
            <div id="wf-nodes-layer">${nodesHtml}</div>
            <svg class="wf-live-svg" id="wf-live-svg" width="3600" height="2400" style="display:none">
              <defs>
                <marker id="wf-arr-live" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                  <path d="M 1 1.5 L 8.5 5 L 1 8.5" fill="none" stroke="var(--gemini)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
                </marker>
              </defs>
              <path id="wf-live-wire" class="wf-live-wire" d="" fill="none" marker-end="url(#wf-arr-live)" />
              <circle id="wf-live-dot" class="wf-live-dot" cx="0" cy="0" r="4.5" />
            </svg>
          </div>
          ${renderFloatingMenuHtml()}
        </div>
        ${diagHtml}
        ${wf.runState ? renderRunPanelHtml() : ''}
      </div>

      ${renderRightDrawerHtml(display)}
    </div>
  `;

  if (openDetail) {
    const detail = root.querySelector('.wf-human-box .wait-reason details');
    if (detail?.textContent === openDetail) detail.open = true;
  }
  const stage = root.querySelector('#wf-stage');
  if (readonly && wf.runState && stage?.clientWidth && stage.clientHeight && graph.nodes.length) {
    const {id,revision} = wf.runState;
    const size = [stage.clientWidth,stage.clientHeight].join('x');
    if (!wf.runView || wf.runView.id !== id || wf.runView.revision !== revision || wf.runView.size !== size) {
      fitCanvasToGraph(graph);
      const {x,y,zoom} = graph.viewport;
      root.querySelector('#wf-world').style.transform = `translate(${x}px,${y}px) scale(${zoom})`;
      stage.querySelector('.wf-zoom-bar .mono').textContent = Math.round(zoom*100) + '%';
    }
    wf.runView = {id,revision,size,graph};
  }
  bindWorkflowEvents(root, display);
  if (readonly && wf.runState) paintWorkflowMotion(root, wf.runState);
}

// ==================== WIRE CONNECTION & NODE CREATION HELPERS ====================
export function moduleSeats(mod, participants) {
  if (mod?.mode === 'human') return [];
  const seats = participants.map(p => p.id);
  if (mod?.agents?.length) return mod.agents.filter(id => seats.includes(id));
  return seats.slice(0, mod?.mode === 'worktree' ? 2 : mod?.mode === 'single' ? 1 : 0);
}

export function applyWorkflowModule(graph, raw, id, modules, participants) {
  const prev = resolveDisplayNode(raw, modules);
  const mod = modules.get(id);
  if (!mod) throw new Error('复用步骤不存在');
  raw.module = id;
  raw.name = mod.name || raw.name;
  for (const key of ['mode', 'outputs', 'output_labels', 'output_conditions', 'pause_outputs', 'route_policy', 'route_agent', 'merge_agent']) {
    delete raw[key];
  }
  if (mod.mode === 'human') {
    raw.agents = [];
    delete raw.agent_overrides;
  } else if (mod.agents?.length) {
    raw.agents = moduleSeats(mod, participants);
  } else if (mod.mode === 'single' && prev.agents.length) {
    raw.agents = [...prev.agents];
  } else if (mod.mode === 'worktree' && prev.agents.length < 2) {
    raw.agents = [...new Set([...prev.agents, ...participants.map(p => p.id)])].slice(0, 2);
  }
  pruneSeatOverrides(raw, modules);
  alignWorkflowOutputs(graph, raw, prev, resolveDisplayNode(raw, modules));
}

function createNodeObject({ kind = 'step', moduleId = null, x = 80, y = 160 }) {
  const existingIds = wf.draftGraph.nodes.map((n) => n.id);
  const pos = { x: Math.round(x / 10) * 10, y: Math.round(y / 10) * 10 };
  if (kind === 'start') {
    return { id: uniqueId('start', existingIds), kind: 'start', name: '开始', position: pos };
  }
  if (kind === 'end') {
    return { id: uniqueId('end', existingIds), kind: 'end', name: '结束', position: pos };
  }
  if (moduleId) {
    const mod = wf.modulesById.get(moduleId);
    const participants = state.chatData?.participants || [];
    return {
      id: uniqueId(moduleId, existingIds),
      module: moduleId,
      name: mod?.name || moduleId,
      agents: moduleSeats(mod, participants),
      position: pos,
    };
  }
  const participants = state.chatData?.participants || [];
  return {
    id: uniqueId('step', existingIds),
    kind: 'step',
    name: '自定义步骤',
    mode: 'single',
    agents: participants.length ? [participants[0].id] : [],
    outputs: ['completed'],
    output_labels: { completed: '完成后' },
    task: '',
    position: pos,
  };
}

function viewportCenterPosition(stage, kind = 'step') {
  const isTerm = kind === 'start' || kind === 'end';
  const w = isTerm ? TERM_SIZE : STEP_W;
  const h = isTerm ? TERM_SIZE : STEP_H;
  const vp = wf.draftGraph.viewport || { x: 40, y: 40, zoom: 1 };
  const zoom = vp.zoom || 1;
  const rawW = stage?.clientWidth || 780;
  const rawH = stage?.clientHeight || 420;
  // Adding a node selects it and opens the 344px right drawer if currently closed
  const visW = !wf.selection && rawW > 660 ? rawW - 344 : rawW;
  let x = Math.round(((visW / 2 - vp.x) / zoom - w / 2) / 10) * 10;
  let y = Math.round(((rawH / 2 - vp.y) / zoom - h / 2) / 10) * 10;
  const nodes = wf.draftGraph.nodes || [];
  for (let i = 0; i < 12; i++) {
    const occupied = nodes.some(
      (n) => n.position && Math.abs(n.position.x - x) < 26 && Math.abs(n.position.y - y) < 26,
    );
    if (!occupied) break;
    x += 30;
    y += 30;
  }
  return { x, y };
}

function commitWire(options) {
  try {
    const edge = connectWorkflowEdge(wf.draftGraph, options, wf.modulesById);
    wf.selection = { type:'edge', id:edge.id };
    wf.floatingMenu = null;
    markDraftDirty();
  } catch (err) {
    toast(err.message);
  }
  renderWorkflowWorkspace();
}

function connectNodesSmart({ sourceId, targetId, sourceHandle, targetHandle, clientX, clientY, stageRect }) {
  const rawSrc = wf.draftGraph.nodes.find(n => n.id === sourceId);
  const rawDst = wf.draftGraph.nodes.find(n => n.id === targetId);
  if (!rawSrc || !rawDst || sourceId === targetId || rawDst.kind === 'start' || rawSrc.kind === 'end') return;
  if (rawSrc.kind === 'start' && !outputEdges(wf.draftGraph, sourceId, 'next').length) {
    commitWire({ sourceId, outcome:'next', targetId, sourceHandle, targetHandle });
    return;
  }
  const x = Math.max(8, Math.min((stageRect?.width || 600) - 272, clientX - (stageRect?.left || 0)));
  const y = Math.max(8, Math.min((stageRect?.height || 400) - 340, clientY - (stageRect?.top || 0)));
  wf.floatingMenu = {kind:'outcome', x, y, source:sourceId, sourceHandle, target:targetId, targetHandle};
  renderWorkflowWorkspace();
}

function openBranchModal(raw, wire) {
  const graph = wf.draftGraph;
  openModal(`<div class="modal-head"><h2 class="modal-title">新建自定义出口</h2>
    <button type="button" class="icon-btn" data-close-modal>✕</button></div>
    <form id="wf-branch-form" class="modal-body">
      <div id="wf-branch-error" class="form-error" hidden></div>
      <label class="field-group">出口名称<input id="wf-branch-name" class="input" required maxlength="40" placeholder="例如：前端返工"></label>
      <label class="field-group">触发条件（可选）<textarea id="wf-branch-condition" class="textarea" rows="3" maxlength="500"
        placeholder="例如：只有页面布局或交互未通过验收时，选择此出口"></textarea></label>
    </form>
    <div class="modal-foot"><button type="button" class="btn btn-secondary" data-close-modal>取消</button>
      <button type="submit" form="wf-branch-form" class="btn btn-primary" id="wf-branch-save">${wire ? '新建并连接' : '新建出口'}</button></div>`, dialog => {
    dialog.querySelectorAll('[data-close-modal]').forEach(b => b.onclick = closeModal);
    dialog.querySelector('#wf-branch-name').focus();
    dialog.querySelector('#wf-branch-form').onsubmit = e => {
      e.preventDefault();
      try {
        if (graph !== wf.draftGraph || !graph.nodes.includes(raw)) throw new Error('步骤已更改，请重新选择');
        const outcome = addWorkflowOutput(raw, wf.modulesById, dialog.querySelector('#wf-branch-name').value, dialog.querySelector('#wf-branch-condition').value);
        closeModal();
        if (wire) commitWire({...wire, outcome});
        else {
          markDraftDirty();
          renderWorkflowWorkspace();
        }
      } catch (err) {
        const box = dialog.querySelector('#wf-branch-error');
        box.hidden = false;
        box.textContent = err.message;
      }
    };
  });
}

// ==================== EVENT BINDINGS ====================
function bindWorkflowEvents(root, display) {
  const { graph, readonly } = display;
  const stage = root.querySelector('#wf-stage');
  const world = root.querySelector('#wf-world');
  const edgesLayer = root.querySelector('#wf-edges-layer');

  const toWorld = (clientX, clientY) => {
    const rect = stage.getBoundingClientRect();
    const vp = graph.viewport || { x: 40, y: 40, zoom: 1 };
    return {
      x: (clientX - rect.left - vp.x) / vp.zoom,
      y: (clientY - rect.top - vp.y) / vp.zoom,
    };
  };

  const refreshEdgesLive = () => {
    if (!edgesLayer) return;
    const dispNodes = graph.nodes.map((n) => resolveDisplayNode(n, wf.modulesById));
    edgesLayer.innerHTML = renderEdgesSvgHtml(dispNodes, graph.edges, {
      errors: display.errors,
      loopCounts: display.loopCounts,
      run: readonly ? wf.runState : null,
      selectedEdgeId: wf.selection?.type === 'edge' ? wf.selection.id : null,
      readonly,
    });
  };

  // Topbar bindings
  root.querySelector('#wf-toggle-left')?.addEventListener('click', () => {
    wf.leftCollapsed = !wf.leftCollapsed;
    renderWorkflowWorkspace();
  });
  root.querySelector('#wf-btn-library')?.addEventListener('click', () => openWorkflowLibraryModal());
  root.querySelector('#wf-btn-new')?.addEventListener('click', () => void createNewWorkflow());
  root.querySelector('#wf-btn-save-lib')?.addEventListener('click', () => openSaveWorkflowModal());
  root.querySelector('#wf-btn-save')?.addEventListener('click', () => void saveDraft());
  const displayedRun = wf.runState;
  root.querySelectorAll('#wf-fix-reviewer, [data-edit-reviewer], [data-edit-execution]').forEach(button => {
    button.onclick = () => {
      if (!displayedRun || wf.runState?.id !== displayedRun.id ||
          wf.busyAction || wf.applyingDraft || wf.chatId !== state.activeChatId) return;
      const execution = button.dataset.editExecution;
      let id = execution || button.dataset.editReviewer;
      if (!id) {
        if (wf.runState.current_entry_id !== displayedRun.current_entry_id ||
            wf.runState.wait_reason?.code !== 'no_reviewer') return;
        id = displayedRun.entries.find(e => e.id === displayedRun.current_entry_id)?.node_id;
      }
      const draft = wf.draftGraph?.nodes.find(n => n.id === id);
      const mode = draft && resolveDisplayNode(draft, wf.modulesById).mode;
      if (execution ? !Object.hasOwn(EXECUTION_MODES, mode) : mode !== 'review_panel') {
        toast(execution ? '当前编辑的流程没有对应执行块，请在「编辑流程」中核对步骤。'
          : '当前编辑的流程没有对应审查块，请在「编辑流程」中核对步骤。');
        return;
      }
      selectWorkflowDraft(id);
      renderWorkflowWorkspace();
      root.querySelector(execution ? '[data-wfi-execution][aria-pressed="true"]' : '[data-wfi-toggle-seat]')?.focus();
    };
  });
  root.querySelector('#wf-btn-apply')?.addEventListener('click', () => void applyDraftToPausedRun(displayedRun));
  root.querySelector('#wf-btn-reload')?.addEventListener('click', () => {
    void loadWorkflowForChat(state.activeChatId, { keepDraft: false });
  });
  root.querySelector('#wf-btn-start')?.addEventListener('click', () => void openStartRunModal());
  root.querySelector('#wf-btn-layout')?.addEventListener('click', () => {
    if (readonly) return;
    autoLayoutGraph(wf.draftGraph, { clearWaypoints: true });
    fitCanvasToGraph();
    markDraftDirty({ validateSoon: false });
    renderWorkflowWorkspace();
    toast('已整理画布布局');
  });
  root.querySelectorAll('[data-wf-mode]').forEach((b) => {
    b.onclick = () => {
      wf.canvasMode = b.dataset.wfMode;
      wf.selection = null;
      wf.floatingMenu = null;
      renderWorkflowWorkspace();
    };
  });
  root.querySelector('#wf-run-select')?.addEventListener('change', (e) => {
    const wid = Number(e.currentTarget.value);
    if (wid) {
      wf.selectedRunId = wid;
      wf.canvasMode = 'run';
      void refreshWorkflowRun(state.activeChatId, wid);
    }
  });

  // Empty state quick apply
  root.querySelectorAll('[data-wf-empty-apply]').forEach((b) => {
    b.onclick = () => {
      const tpl = wf.workflows.find((w) => w.id === b.dataset.wfEmptyApply);
      if (tpl) void applySavedWorkflow(tpl);
    };
  });

  // Left palette: fold persistence, click & HTML5 drag-to-canvas
  const scopedFold = root.querySelector('#wf-scoped-fold');
  if (scopedFold) {
    scopedFold.ontoggle = () => {
      wf.scopedModsOpen = scopedFold.open;
    };
  }
  root.querySelector('#wf-new-module')?.addEventListener('click', () => openModuleEditorModal(null));
  root.querySelectorAll('[data-wf-edit-mod]').forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      const m = wf.modulesById.get(b.dataset.wfEditMod);
      if (m) openModuleEditorModal(m);
    };
  });
  root.querySelectorAll('[data-wf-add-kind]').forEach((b) => {
    b.onclick = () => {
      if (readonly) return;
      const kind = b.dataset.wfAddKind;
      const pos = viewportCenterPosition(stage, kind);
      const node = createNodeObject({ kind, x: pos.x, y: pos.y });
      wf.draftGraph.nodes.push(node);
      wf.selection = { type: 'node', id: node.id };
      markDraftDirty();
      renderWorkflowWorkspace();
    };
  });
  root.querySelectorAll('[data-wf-add-mod]').forEach((el) => {
    el.onclick = () => {
      if (readonly) return;
      const pos = viewportCenterPosition(stage, 'step');
      const node = createNodeObject({ moduleId: el.dataset.wfAddMod, x: pos.x, y: pos.y });
      wf.draftGraph.nodes.push(node);
      wf.selection = { type: 'node', id: node.id };
      markDraftDirty();
      renderWorkflowWorkspace();
    };
  });

  if (!readonly && stage) {
    root.querySelectorAll('[data-wf-drag-kind], [data-wf-drag-mod]').forEach((el) => {
      el.addEventListener('dragstart', (e) => {
        const payload = el.dataset.wfDragMod
          ? { type: 'mod', id: el.dataset.wfDragMod }
          : { type: 'kind', id: el.dataset.wfDragKind };
        e.dataTransfer.setData('application/x-wf-node', JSON.stringify(payload));
        e.dataTransfer.effectAllowed = 'copy';
      });
    });
    stage.addEventListener('dragover', (e) => {
      if (e.dataTransfer.types.includes('application/x-wf-node')) {
        e.preventDefault();
        e.dataTransfer.dropEffect = 'copy';
        stage.classList.add('drag-over');
      }
    });
    stage.addEventListener('dragleave', () => stage.classList.remove('drag-over'));
    stage.addEventListener('drop', (e) => {
      stage.classList.remove('drag-over');
      const raw = e.dataTransfer.getData('application/x-wf-node');
      if (!raw) return;
      e.preventDefault();
      try {
        const info = JSON.parse(raw);
        const pt = toWorld(e.clientX, e.clientY);
        const w = info.type === 'kind' && info.id !== 'step' ? TERM_SIZE : STEP_W;
        const h = info.type === 'kind' && info.id !== 'step' ? TERM_SIZE : STEP_H;
        const node = createNodeObject({
          kind: info.type === 'kind' ? info.id : 'step',
          moduleId: info.type === 'mod' ? info.id : null,
          x: pt.x - w / 2,
          y: pt.y - h / 2,
        });
        wf.draftGraph.nodes.push(node);
        wf.selection = { type: 'node', id: node.id };
        markDraftDirty();
        renderWorkflowWorkspace();
      } catch {
        /* Ignore invalid drop payload. */
      }
    });
  }

  // Zoom controls
  const setZoom = (nextZoom) => {
    graph.viewport = graph.viewport || { x: 40, y: 40, zoom: 1 };
    graph.viewport.zoom = Math.min(1.8, Math.max(0.45, Math.round(nextZoom * 100) / 100));
    renderWorkflowWorkspace();
  };
  root.querySelector('#wf-zoom-in')?.addEventListener('click', () => setZoom((graph.viewport?.zoom || 1) + 0.12));
  root.querySelector('#wf-zoom-out')?.addEventListener('click', () => setZoom((graph.viewport?.zoom || 1) - 0.12));
  root.querySelector('#wf-zoom-fit')?.addEventListener('click', () => {
    fitCanvasToGraph(graph);
    renderWorkflowWorkspace();
  });
  stage?.addEventListener(
    'wheel',
    (e) => {
      if (e.target.closest('.wf-float-menu')) return;
      e.preventDefault();
      const delta = e.deltaY > 0 ? -0.08 : 0.08;
      setZoom((graph.viewport?.zoom || 1) + delta);
    },
    { passive: false },
  );

  // Diagnostic chips
  root.querySelectorAll('[data-wf-loc-node], [data-wf-loc-edge]').forEach((b) => {
    b.onclick = () => {
      const nid = b.dataset.wfLocNode;
      const eid = b.dataset.wfLocEdge;
      if (nid) {
        wf.selection = { type: 'node', id: nid };
        const n = graph.nodes.find((x) => x.id === nid);
        if (n?.position && stage) {
          const z = graph.viewport?.zoom || 1;
          graph.viewport = {
            x: Math.round(stage.clientWidth / 2 - (n.position.x + STEP_W / 2) * z),
            y: Math.round(stage.clientHeight / 2 - (n.position.y + STEP_H / 2) * z),
            zoom: z,
          };
        }
      } else if (eid) {
        wf.selection = { type: 'edge', id: eid };
      }
      renderWorkflowWorkspace();
    };
  });

  // Floating menu actions (outcome picker or spawn node from dropped wire)
  if (wf.floatingMenu) {
    const m = wf.floatingMenu;
    const wire = {sourceId:m.source, targetId:m.target, sourceHandle:m.sourceHandle, targetHandle:m.targetHandle};
    root.querySelectorAll('[data-wf-pick-out]').forEach(b => {
      b.onclick = () => commitWire({...wire, outcome:b.dataset.wfPickOut});
    });
    root.querySelectorAll('[data-wf-replace-edge]').forEach(b => {
      const edge = graph.edges.find(e => e.id === b.dataset.wfReplaceEdge);
      b.onclick = () => commitWire({...wire, outcome:edge.outcome || 'completed', replaceId:edge.id});
    });
    root.querySelector('[data-wf-pick-new-branch]')?.addEventListener('click', () => {
      const raw = graph.nodes.find(n => n.id === m.source);
      wf.floatingMenu = null;
      renderWorkflowWorkspace();
      openBranchModal(raw, wire);
    });
    root.querySelectorAll('[data-wf-spawn-mod], [data-wf-spawn-kind]').forEach((b) => {
      b.onclick = () => {
        const m = wf.floatingMenu;
        const isEnd = b.dataset.wfSpawnKind === 'end';
        const node = createNodeObject({
          kind: b.dataset.wfSpawnKind || 'step',
          moduleId: b.dataset.wfSpawnMod || null,
          x: m.worldX - (isEnd ? TERM_SIZE / 2 : 0),
          y: m.worldY - (isEnd ? TERM_SIZE / 2 : STEP_H / 2),
        });
        wf.draftGraph.nodes.push(node);
        markDraftDirty({ validateSoon: false });
        const opp = { right: 'left', left: 'right', bottom: 'top', top: 'bottom' }[m.sourceHandle] || 'left';
        connectNodesSmart({
          sourceId: m.source,
          targetId: node.id,
          sourceHandle: m.sourceHandle,
          targetHandle: opp,
          clientX: (stage?.getBoundingClientRect().left || 0) + m.x,
          clientY: (stage?.getBoundingClientRect().top || 0) + m.y,
          stageRect: stage?.getBoundingClientRect(),
        });
        if (!wf.floatingMenu) {
          wf.selection = { type: 'node', id: node.id };
          renderWorkflowWorkspace();
        }
      };
    });
  }

  // Feishu-style 4-side anchor handle drag-to-wire
  if (!readonly && stage) {
    const HANDLE_NORMALS = {
      top: { nx: 0, ny: -1 },
      right: { nx: 1, ny: 0 },
      bottom: { nx: 0, ny: 1 },
      left: { nx: -1, ny: 0 },
    };
    root.querySelectorAll('[data-wf-handle]').forEach((hBtn) => {
      hBtn.onpointerdown = (e) => {
        if (e.button !== 0) return;
        e.stopPropagation();
        e.preventDefault();
        wf.floatingMenu = null;
        const [sourceId, sourceHandle] = hBtn.dataset.wfHandle.split(':');
        const srcRaw = graph.nodes.find((n) => n.id === sourceId);
        if (!srcRaw) return;
        const hRect = hBtn.getBoundingClientRect();
        const origin = toWorld(hRect.left + hRect.width / 2, hRect.top + hRect.height / 2);
        const norm = HANDLE_NORMALS[sourceHandle] || HANDLE_NORMALS.right;
        const startPt = { x: origin.x, y: origin.y, nx: norm.nx, ny: norm.ny };
        const liveSvg = root.querySelector('#wf-live-svg');
        const liveWire = root.querySelector('#wf-live-wire');
        const liveDot = root.querySelector('#wf-live-dot');
        if (liveSvg) liveSvg.style.display = 'block';
        if (liveDot) {
          liveDot.setAttribute('cx', String(startPt.x));
          liveDot.setAttribute('cy', String(startPt.y));
        }
        if (liveWire) {
          liveWire.setAttribute('d', `M ${startPt.x} ${startPt.y} L ${startPt.x} ${startPt.y}`);
        }
        wf.interacting = true;

        let hoveredNodeEl = null;
        let hoveredHandle = null;

        const onMove = (me) => {
          const elUnder = document.elementFromPoint(me.clientX, me.clientY);
          const hUnder = elUnder?.closest?.('[data-wf-handle]');
          const nUnder = elUnder?.closest?.('[data-wf-node]');
          if (hoveredNodeEl && hoveredNodeEl !== nUnder) hoveredNodeEl.classList.remove('drop-target');
          hoveredNodeEl = nUnder && nUnder.dataset.wfNode !== sourceId ? nUnder : null;
          if (hoveredNodeEl) hoveredNodeEl.classList.add('drop-target');
          hoveredHandle =
            hUnder && hoveredNodeEl && hUnder.dataset.wfHandle.startsWith(`${hoveredNodeEl.dataset.wfNode}:`)
              ? hUnder.dataset.wfHandle.split(':')[1]
              : null;

          // Snap live wire tip cleanly to hovered target handle center when hovering a handle
          let endPt;
          if (hoveredHandle && hUnder) {
            const tr = hUnder.getBoundingClientRect();
            endPt = toWorld(tr.left + tr.width / 2, tr.top + tr.height / 2);
          } else {
            endPt = toWorld(me.clientX, me.clientY);
          }
          const pull = Math.min(130, Math.max(40, Math.hypot(endPt.x - startPt.x, endPt.y - startPt.y) * 0.42));
          const c1x = startPt.x + startPt.nx * pull;
          const c1y = startPt.y + startPt.ny * pull;
          const endNorm = hoveredHandle ? HANDLE_NORMALS[hoveredHandle] : null;
          const c2x = endNorm ? endPt.x + endNorm.nx * pull : endPt.x;
          const c2y = endNorm ? endPt.y + endNorm.ny * pull : endPt.y;
          if (liveWire) {
            liveWire.setAttribute('d', `M ${startPt.x} ${startPt.y} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${endPt.x} ${endPt.y}`);
          }
          if (liveDot) {
            liveDot.setAttribute('cx', String(endPt.x));
            liveDot.setAttribute('cy', String(endPt.y));
          }
        };

        const cleanup = () => {
          wf.interacting = false;
          window.removeEventListener('pointermove', onMove);
          window.removeEventListener('pointerup', onUp);
          window.removeEventListener('pointercancel', onCancel);
          if (liveSvg) liveSvg.style.display = 'none';
          if (liveWire) liveWire.setAttribute('d', '');
          if (hoveredNodeEl) hoveredNodeEl.classList.remove('drop-target');
        };

        const onCancel = () => cleanup();

        const onUp = (ue) => {
          const targetEl = hoveredNodeEl;
          const targetH = hoveredHandle;
          cleanup();

          const stageRect = stage.getBoundingClientRect();
          if (targetEl) {
            const targetId = targetEl.dataset.wfNode;
            const opp = { right: 'left', left: 'right', bottom: 'top', top: 'bottom' }[sourceHandle] || 'left';
            connectNodesSmart({
              sourceId,
              targetId,
              sourceHandle,
              targetHandle: targetH || opp,
              clientX: ue.clientX,
              clientY: ue.clientY,
              stageRect,
            });
            return;
          }
          // Dropped in open canvas -> offer Feishu quick-spawn menu
          const endPt = toWorld(ue.clientX, ue.clientY);
          if (Math.hypot(endPt.x - startPt.x, endPt.y - startPt.y) > 28) {
            wf.floatingMenu = {
              kind: 'spawn',
              x: Math.min(stageRect.width - 190, Math.max(12, ue.clientX - stageRect.left)),
              y: Math.min(stageRect.height - 230, Math.max(12, ue.clientY - stageRect.top)),
              worldX: endPt.x,
              worldY: endPt.y,
              source: sourceId,
              sourceHandle,
            };
            renderWorkflowWorkspace();
          }
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onCancel);
      };
    });
  }

  // Edge clicks (delegated on #wf-edges-layer so live SVG re-renders never lose selection clickability)
  if (edgesLayer) {
    edgesLayer.onclick = (e) => {
      if (e.target.closest('[data-wf-wp], [data-wf-wp-add]')) return;
      const g = e.target.closest('[data-wf-edge]');
      if (!g) return;
      e.stopPropagation();
      wf.floatingMenu = null;
      wf.selection = { type: 'edge', id: g.dataset.wfEdge };
      renderWorkflowWorkspace();
    };
  }

  if (!readonly) {
    root.querySelectorAll('[data-wf-wp-add]').forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const edge = wf.draftGraph.edges.find((x) => x.id === btn.dataset.wfWpAdd);
        if (!edge) return;
        edge.waypoints = Array.isArray(edge.waypoints) ? edge.waypoints : [];
        if (edge.waypoints.length >= 8) return;
        edge.waypoints.push({ x: Number(btn.dataset.wx), y: Number(btn.dataset.wy) });
        markDraftDirty({ validateSoon: false });
        renderWorkflowWorkspace();
      };
    });

    root.querySelectorAll('[data-wf-wp]').forEach((dot) => {
      const [edgeId, idxStr] = dot.dataset.wfWp.split(':');
      const idx = Number(idxStr);
      dot.ondblclick = (e) => {
        e.stopPropagation();
        const edge = wf.draftGraph.edges.find((x) => x.id === edgeId);
        if (!edge?.waypoints) return;
        edge.waypoints.splice(idx, 1);
        if (!edge.waypoints.length) delete edge.waypoints;
        markDraftDirty({ validateSoon: false });
        renderWorkflowWorkspace();
      };
      dot.onpointerdown = (e) => {
        if (e.button !== 0) return;
        e.stopPropagation();
        const edge = wf.draftGraph.edges.find((x) => x.id === edgeId);
        if (!edge?.waypoints?.[idx]) return;
        const onMove = (me) => {
          const pt = toWorld(me.clientX, me.clientY);
          edge.waypoints[idx] = { x: Math.round(pt.x / 10) * 10, y: Math.round(pt.y / 10) * 10 };
          refreshEdgesLive();
        };
        const onUp = () => {
          window.removeEventListener('pointermove', onMove);
          window.removeEventListener('pointerup', onUp);
          markDraftDirty({ validateSoon: false });
          renderWorkflowWorkspace();
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
      };
    });
  }

  // Node drag, select & double-click quick rename
  root.querySelectorAll('[data-wf-node]').forEach((el) => {
    const nodeId = el.dataset.wfNode;
    el.ondblclick = (e) => {
      if (readonly || e.target.closest('button')) return;
      e.stopPropagation();
      wf.selection = { type: 'node', id: nodeId };
      wf.floatingMenu = null;
      renderWorkflowWorkspace();
      const nameInp = document.querySelector('#wfi-name');
      if (nameInp) {
        nameInp.focus();
        nameInp.select();
      }
    };
    el.onpointerdown = (e) => {
      if (e.button !== 0 || e.target.closest('button')) return;
      e.stopPropagation();
      wf.floatingMenu = null;
      const rawNode = graph.nodes.find((n) => n.id === nodeId);
      if (!rawNode) return;
      const startX = e.clientX;
      const startY = e.clientY;
      const origX = rawNode.position?.x || 0;
      const origY = rawNode.position?.y || 0;
      const zoom = graph.viewport?.zoom || 1;
      let moved = false;

      const onMove = (me) => {
        if (readonly) return;
        const dx = (me.clientX - startX) / zoom;
        const dy = (me.clientY - startY) / zoom;
        if (!moved && Math.hypot(dx, dy) < 4) return;
        moved = true;
        wf.interacting = true;
        const nx = Math.round((origX + dx) / 10) * 10;
        const ny = Math.round((origY + dy) / 10) * 10;
        rawNode.position = { x: nx, y: ny };
        el.style.left = `${nx}px`;
        el.style.top = `${ny}px`;
        refreshEdgesLive();
      };
      const onUp = () => {
        wf.interacting = false;
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        if (moved) {
          markDraftDirty({ validateSoon: false });
          renderWorkflowWorkspace();
        } else {
          wf.selection = { type: 'node', id: nodeId };
          renderWorkflowWorkspace();
        }
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    };
  });

  // Canvas background pan & deselect
  if (stage) {
    stage.onpointerdown = (e) => {
      if (
        e.button !== 0 ||
        e.target.closest('[data-wf-node], [data-wf-edge], .wf-zoom-bar, .wf-empty-overlay, .wf-float-menu')
      ) {
        return;
      }
      const startX = e.clientX;
      const startY = e.clientY;
      const vp = graph.viewport || { x: 40, y: 40, zoom: 1 };
      const origX = vp.x;
      const origY = vp.y;
      let panned = false;

      const onMove = (me) => {
        const dx = me.clientX - startX;
        const dy = me.clientY - startY;
        if (!panned && Math.hypot(dx, dy) < 4) return;
        panned = true;
        graph.viewport = { x: Math.round(origX + dx), y: Math.round(origY + dy), zoom: vp.zoom };
        if (world) world.style.transform = `translate(${graph.viewport.x}px, ${graph.viewport.y}px) scale(${vp.zoom})`;
      };
      const onUp = () => {
        wf.interacting = false;
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        if (!panned && (wf.selection || wf.floatingMenu)) {
          wf.selection = null;
          wf.floatingMenu = null;
          renderWorkflowWorkspace();
        }
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    };
  }

  bindInspectorEvents(root, display);
  bindRunPanelEvents(root);
}

function bindInspectorEvents(root, display) {
  const { readonly } = display;
  const ins = root.querySelector('#wf-inspector');
  if (!ins) return;

  const advFold = ins.querySelector('#wfi-adv-fold');
  if (advFold) {
    advFold.ontoggle = () => {
      wf.advancedOpen = advFold.open;
    };
  }
  ins.querySelector('#wfi-close')?.addEventListener('click', () => {
    wf.selection = null;
    renderWorkflowWorkspace();
  });
  ins.querySelectorAll('[data-wfi-route]').forEach(button => {
    button.onclick = () => {
      wf.selection = {type:'edge', id:button.dataset.wfiRoute};
      renderWorkflowWorkspace();
    };
  });
  ins.querySelectorAll('[data-wfi-native-settings]').forEach((button) => {
    button.onclick = () => void openNativePermissions(button.dataset.wfiNativeSettings);
  });
  ins.querySelectorAll('[data-wfi-expand-seat]').forEach((b) => {
    b.onclick = () => {
      const sid = b.dataset.wfiExpandSeat;
      const nid = wf.selection?.id;
      if (!nid || !sid) return;
      const key = `${nid}:${sid}`;
      if (wf.expandedSeats.has(key)) wf.expandedSeats.delete(key);
      else wf.expandedSeats.add(key);
      renderWorkflowWorkspace();
    };
  });

  if (readonly) {
    ins.querySelectorAll('[data-wfi-edit-role]').forEach((button) => {
      button.onclick = () => {
        const cid = wf.chatId, wid = wf.runState.id, nid = wf.selection.id, sid = button.dataset.wfiEditRole;
        const initial = wf.runState.nodes[nid].agent_overrides?.[sid]?.role_card || '';
        openModal(`<div class="modal-head"><h2 class="modal-title">阶段角色卡 · @${escapeHtml(sid)}</h2></div>
          <div class="modal-body"><textarea class="textarea" aria-label="阶段角色卡" rows="5" maxlength="16000">${escapeHtml(initial)}</textarea></div>
          <div class="modal-foot"><button class="btn btn-secondary">取消</button><button class="btn btn-primary">保存到本次运行</button></div>`, dialog => {
          dialog.querySelector('.btn-secondary').onclick = closeModal;
          const save = dialog.querySelector('.btn-primary');
          save.onclick = async () => {
            save.disabled = true;
            try {
              await api.setWorkflowRoleCard(cid, wid, {node_id: nid, seat_id: sid, role_card: dialog.querySelector('textarea').value});
              closeModal();
              toast('已保存，下次派发时生效');
              if (wf.chatId === cid && wf.selectedRunId === wid) await refreshWorkflowRun(cid, wid);
            } catch (error) {
              toast(error.message);
              save.disabled = false;
            }
          };
        });
      };
    });
    return;
  }

  if (wf.selection?.type === 'node') {
    const raw = wf.draftGraph.nodes.find((n) => n.id === wf.selection.id);
    if (!raw) return;

    if (ins.querySelector('#wfi-rounds')) bindRoundLimit(ins, 'wfi-rounds', limit => {
      raw.max_rounds = limit;
      markDraftDirty();
      renderWorkflowWorkspace();
    });
    ins.querySelector('#wfi-del-node')?.addEventListener('click', () => {
      const nid = raw.id;
      wf.draftGraph.nodes = wf.draftGraph.nodes.filter((n) => n.id !== nid);
      wf.draftGraph.edges = wf.draftGraph.edges.filter((e) => e.source !== nid && e.target !== nid);
      for (const n of wf.draftGraph.nodes) {
        if (Array.isArray(n.inputs)) n.inputs = n.inputs.filter((x) => x !== nid);
      }
      wf.selection = null;
      markDraftDirty();
      renderWorkflowWorkspace();
    });

    ins.querySelector('#wfi-name')?.addEventListener('input', (e) => {
      const val = stripCtrl(e.currentTarget.value, 60);
      if (val) raw.name = val;
      else delete raw.name;
      const cardTitle = root.querySelector(`[data-wf-node="${CSS.escape(raw.id)}"] .wf-card-title, [data-wf-node="${CSS.escape(raw.id)}"] .wf-node-mini-lbl`);
      if (cardTitle) cardTitle.textContent = val || raw.id;
      markDraftDirty({ validateSoon: false });
    });

    const cid = state.activeChatId;
    const setSeat = (sid, action = 'toggle') => {
      if (cid !== state.activeChatId || wf.canvasMode !== 'draft' || !wf.draftGraph.nodes.includes(raw)) return;
      const { agents, mode } = resolveDisplayNode(raw, wf.modulesById);
      if (action === 'add' && agents.includes(sid)) return;
      if (action === 'removeMissing' && (!agents.includes(sid) || state.chatData?.participants?.some(p => p.id === sid))) return;
      raw.agents = agents.includes(sid) ? agents.filter(id => id !== sid) : [...agents, sid];
      const next = resolveDisplayNode(raw, wf.modulesById);
      if (next.merge_agent && !raw.agents.includes(next.merge_agent)) setMergeAgent(raw, null, wf.modulesById);
      if (action === 'removeMissing' && next.route_policy === 'reviewer' && next.route_agent === sid) {
        raw.route_agent = null; // Override a stale reviewer inherited from a module, too.
        toast('已移除离群席位，选线改为本块第一席');
      } else if (next.route_policy === 'designated' && !raw.agents.includes(next.route_agent)) {
        raw.route_policy = 'auto';
        delete raw.route_agent;
        toast('指定席位已移除，选线方式已改为自动');
      }
      pruneSeatOverrides(raw, wf.modulesById);
      if (mode === 'worktree' && raw.agents.length <= 1) {
        syncNodeModeAndEdges(wf.draftGraph, raw, 'single', wf.modulesById);
        toast('已切回单席执行');
      }
      markDraftDirty();
      renderWorkflowWorkspace();
    };
    const join = agent => hooks.onOpenAddSeat(agent, sid => setSeat(sid, 'add'));
    ins.querySelectorAll('[data-wfi-execution]').forEach(b => {
      b.onclick = () => {
        if (cid !== state.activeChatId || wf.canvasMode !== 'draft' || !wf.draftGraph.nodes.includes(raw)) return;
        const mode = b.dataset.wfiExecution;
        const node = resolveDisplayNode(raw, wf.modulesById);
        if (!Object.hasOwn(EXECUTION_MODES, mode) || !Object.hasOwn(EXECUTION_MODES, node.mode) ||
            node.agents.length < 2 || node.mode === mode) return;
        syncNodeModeAndEdges(wf.draftGraph, raw, mode, wf.modulesById);
        if (raw.mode !== mode) return;
        markDraftDirty();
        renderWorkflowWorkspace();
      };
    });
    ins.querySelector('#wfi-merge-agent')?.addEventListener('change', e => {
      if (cid !== state.activeChatId || wf.canvasMode !== 'draft' || !wf.draftGraph.nodes.includes(raw)) return;
      setMergeAgent(raw, e.currentTarget.value, wf.modulesById);
      markDraftDirty();
    });
    ins.querySelector('#wfi-add-chat-seat')?.addEventListener('click', () => join());
    ins.querySelectorAll('[data-wfi-join-agent]').forEach(b => {
      b.onclick = () => join(state.agents.find(a => a.id === b.dataset.wfiJoinAgent));
    });
    ins.querySelectorAll('[data-wfi-toggle-seat]').forEach(b => {
      b.onclick = () => setSeat(b.dataset.wfiToggleSeat);
    });
    ins.querySelectorAll('[data-wfi-remove-missing]').forEach(b => {
      b.onclick = () => setSeat(b.dataset.wfiRemoveMissing, 'removeMissing');
    });

    ins.querySelector('#wfi-task')?.addEventListener('input', (e) => {
      raw.task = e.currentTarget.value;
      markDraftDirty({ validateSoon: false });
    });

    ins.querySelectorAll('[data-wfi-seat-task], [data-wfi-seat-role]').forEach((ta) => {
      ta.oninput = () => {
        const sid = ta.dataset.wfiSeatTask || ta.dataset.wfiSeatRole;
        const field = ta.dataset.wfiSeatRole ? 'role_card' : 'task';
        const val = ta.value;
        const overrides = ensureEditableSeatOverrides(raw, wf.modulesById);
        if (val.trim()) {
          overrides[sid] = { ...(overrides[sid] || {}), [field]: val };
        } else if (overrides[sid]) {
          delete overrides[sid][field];
          if (!Object.keys(overrides[sid]).length) delete overrides[sid];
          pruneSeatOverrides(raw, wf.modulesById);
        }
        markDraftDirty({ validateSoon: false });
      };
    });

    ins.querySelector('#wfi-save-as-mod')?.addEventListener('click', () => openSaveNodeAsModuleModal(raw));
    ins.querySelector('#wfi-to-free')?.addEventListener('click', () => {
      const disp = resolveDisplayNode(raw, wf.modulesById);
      delete raw.module;
      raw.name = disp.name;
      raw.mode = disp.mode === 'start' || disp.mode === 'end' ? 'single' : disp.mode;
      raw.outputs = [...disp.outputs];
      raw.output_labels = { ...disp.output_labels };
      raw.output_conditions = { ...disp.output_conditions };
      raw.pause_outputs = [...disp.pause_outputs];
      raw.route_policy = disp.route_policy;
      if (disp.route_agent) raw.route_agent = disp.route_agent;
      setMergeAgent(raw, disp.merge_agent);
      raw.agents = [...disp.agents];
      if (Object.keys(disp.agent_overrides || {}).length) {
        raw.agent_overrides = structuredClone(disp.agent_overrides);
      }
      markDraftDirty();
      renderWorkflowWorkspace();
      toast('已转为自由步骤');
    });

    ins.querySelector('#wfi-module')?.addEventListener('change', (e) => {
      const mid = e.currentTarget.value;
      if (mid) {
        applyWorkflowModule(wf.draftGraph, raw, mid, wf.modulesById, state.chatData?.participants || []);
      } else {
        ins.querySelector('#wfi-to-free')?.click();
        return;
      }
      markDraftDirty();
      renderWorkflowWorkspace();
    });

    ins.querySelector('#wfi-mode')?.addEventListener('change', (e) => {
      const m = e.currentTarget.value;
      syncNodeModeAndEdges(wf.draftGraph, raw, m, wf.modulesById);
      if (raw.mode === m) markDraftDirty();
      renderWorkflowWorkspace();
    });

    ins.querySelector('#wfi-prompt')?.addEventListener('input', (e) => {
      const v = e.currentTarget.value;
      if (v) raw.prompt = v;
      else delete raw.prompt;
      markDraftDirty({ validateSoon: false });
    });
    if (ins.querySelector('#wfi-route-policy')) bindRouteEditor(ins, raw, {
      graph:wf.draftGraph, modules:wf.modulesById,
      redraw() { markDraftDirty(); renderWorkflowWorkspace(); },
      edited(labelsChanged) {
        markDraftDirty({validateSoon:false});
        if (labelsChanged) {
          const layer = root.querySelector('#wf-edges-layer');
          if (layer) layer.innerHTML = renderEdgesSvgHtml(workflowNodes(wf.draftGraph), wf.draftGraph.edges, display);
        }
      },
    });
    ins.querySelectorAll('[data-wfi-input]').forEach((chk) => {
      chk.onchange = () => {
        const id = chk.dataset.wfiInput;
        const cur = new Set(raw.inputs || []);
        if (chk.checked) cur.add(id);
        else cur.delete(id);
        raw.inputs = [...cur];
        markDraftDirty();
      };
    });
    ins.querySelector('#wfi-msg-refs')?.addEventListener('change', (e) => {
      const refs = parseListInput(e.currentTarget.value)
        .map((s) => Number(s.replace(/^#/, '')))
        .filter((n) => Number.isInteger(n) && n >= 1);
      raw.message_refs = [...new Set(refs)].slice(0, 50);
      markDraftDirty();
    });
    const syncParams = () => {
      const next = {};
      const m = ins.querySelector('#wfi-p-model')?.value.trim();
      const ef = ins.querySelector('#wfi-p-effort')?.value.trim();
      if (m) next.model = m;
      if (ef) next.effort = ef;
      if (Object.keys(next).length) raw.parameters = next;
      else delete raw.parameters;
      markDraftDirty();
    };
    ins.querySelector('#wfi-p-model')?.addEventListener('change', syncParams);
    ins.querySelector('#wfi-p-effort')?.addEventListener('change', syncParams);
  } else if (wf.selection?.type === 'edge') {
    const edge = wf.draftGraph.edges.find((e) => e.id === wf.selection.id);
    if (!edge) return;
    if (ins.querySelector('#wfi-loops')) bindRoundLimit(ins, 'wfi-loops', limit => {
      edge.loop = true;
      edge.max_loops = limit;
      markDraftDirty();
      renderWorkflowWorkspace();
    });

    ins.querySelector('#wfi-del-edge')?.addEventListener('click', () => {
      wf.draftGraph.edges = wf.draftGraph.edges.filter((e) => e.id !== edge.id);
      wf.selection = null;
      markDraftDirty();
      renderWorkflowWorkspace();
    });
    ins.querySelector('#wfi-edge-label')?.addEventListener('input', (e) => {
      const val = stripCtrl(e.currentTarget.value, 40);
      if (val) edge.label = val;
      else delete edge.label;
      markDraftDirty({ validateSoon: false });
      const dispNodes = wf.draftGraph.nodes.map((n) => resolveDisplayNode(n, wf.modulesById));
      const el = root.querySelector('#wf-edges-layer');
      if (el) {
        el.innerHTML = renderEdgesSvgHtml(dispNodes, wf.draftGraph.edges, {
          errors: display.errors,
          loopCounts: display.loopCounts,
          selectedEdgeId: edge.id,
          readonly,
        });
      }
    });
    ins.querySelector('#wfi-edge-condition')?.addEventListener('input', e => {
      const value = stripCtrl(e.currentTarget.value, 500);
      if (value) edge.condition = value;
      else delete edge.condition;
      markDraftDirty({ validateSoon:false });
    });
    ins.querySelector('#wfi-edge-outcome')?.addEventListener('change', e => {
      commitWire({sourceId:edge.source, outcome:e.currentTarget.value, targetId:edge.target, replaceId:edge.id});
    });
    ins.querySelector('#wfi-edge-target')?.addEventListener('change', e => {
      commitWire({sourceId:edge.source, outcome:edge.outcome || 'completed',
        targetId:e.currentTarget.value === '__pause__' ? null : e.currentTarget.value, replaceId:edge.id});
    });
    ins.querySelector('#wfi-edge-sh')?.addEventListener('change', (e) => {
      if (e.currentTarget.value) edge.source_handle = e.currentTarget.value;
      else delete edge.source_handle;
      markDraftDirty({ validateSoon: false });
      renderWorkflowWorkspace();
    });
    ins.querySelector('#wfi-edge-th')?.addEventListener('change', (e) => {
      if (e.currentTarget.value) edge.target_handle = e.currentTarget.value;
      else delete edge.target_handle;
      markDraftDirty({ validateSoon: false });
      renderWorkflowWorkspace();
    });
    ins.querySelector('#wfi-clear-wp')?.addEventListener('click', () => {
      delete edge.waypoints;
      markDraftDirty({ validateSoon: false });
      renderWorkflowWorkspace();
    });
  }
}

function bindRunPanelEvents(root) {
  const run = wf.runState;
  if (!run) return;

  root.querySelector('#wf-toggle-dock')?.addEventListener('click', () => {
    wf.runDockCollapsed = !wf.runDockCollapsed;
    renderWorkflowWorkspace();
  });
  root.querySelector('#wf-refresh-run')?.addEventListener('click', () => {
    void refreshWorkflowRun(state.activeChatId, run.id);
  });
  root.querySelectorAll('[data-wf-jump-msg]').forEach((b) => {
    b.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      hooks.onJumpToMessage(b.dataset.wfJumpMsg);
    };
  });
  root.querySelectorAll('[data-wf-copy-path]').forEach((b) => {
    b.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      copyPathText(b.dataset.wfCopyPath);
    };
  });
  const noteField = root.querySelector('#wf-act-note');
  if (noteField && run) {
    // Renders during editing, saving and polling must not erase a pending handoff.
    const key = JSON.stringify([wf.chatId, run.id, run.current_entry_id]);
    if (wf.actionNote?.key === key) noteField.value = wf.actionNote.text;
    noteField.addEventListener('input', () => {
      wf.actionNote = { key, text: noteField.value };
    });
  }
  root.querySelector('#wf-act-retry')?.addEventListener('click', () => void submitWorkflowAction({ action: 'retry' }));
  root.querySelector('#wf-act-merge-only')?.addEventListener('click', () => void submitWorkflowAction({ action: 'merge_only' }));
  root.querySelector('#wf-act-cancel')?.addEventListener('click', () => void submitWorkflowAction({ action: 'cancel' }));
  root.querySelectorAll('[data-wf-select]').forEach((b) => {
    b.onclick = () => {
      const note = root.querySelector('#wf-act-note')?.value.trim() || '';
      void submitWorkflowAction({action:'select', outcome:b.dataset.wfSelect, edge_id:b.dataset.wfEdgeId || undefined, note}, run);
    };
  });
}
