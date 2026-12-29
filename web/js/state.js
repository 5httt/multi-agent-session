'use strict';

import { escapeHtml } from './markdown.js';

export const CORE_ACTORS = ['gemini', 'claude', 'gpt'];
export const SCOPE_LABELS = { frontend: '纯前端', backend: '纯后端', fullstack: '全栈' };
export const EFFORT_ORDER = ['auto', 'off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
export const EFFORT_LABELS = {
  auto: '自动',
  off: '关闭',
  none: '无',
  minimal: '极低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '超高',
  max: '极高',
  ultra: '极限',
};

export const BRAND = {
  gemini: {
    name: 'Gemini',
    tone: 'gemini',
    role: '起草 · 定稿 · 讨论',
    svg: `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2C12.6 7.5 16.5 11.4 22 12C16.5 12.6 12.6 16.5 12 22C11.4 16.5 7.5 12.6 2 12C7.5 11.4 11.4 7.5 12 2Z"/></svg>`,
  },
  claude: {
    name: 'Claude',
    tone: 'claude',
    role: '答辩 · 审查 · 前端',
    svg: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M12 3v18M3 12h18M5.6 5.6l12.8 12.8M18.4 5.6L5.6 18.4"/></svg>`,
  },
  gpt: {
    name: 'GPT',
    tone: 'gpt',
    role: '后端开发 · Codex',
    svg: `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 21 7 21 17 12 22 3 17 3 7 12 2"/><circle cx="12" cy="12" r="3"/></svg>`,
  },
};

export const SOURCE_KIND_LABELS = {
  cli: '原生 CLI',
  local_profile: '本地配置',
  api: 'API 模型',
  custom_cli: '本地命令',
  webhook: 'Webhook',
  mcp: 'MCP Agent',
  acp: 'ACP Agent',
};

export const PROTOCOL_LABELS = {
  openai_compatible: 'OpenAI 兼容',
  anthropic: 'Anthropic Messages',
  gemini_api: 'Gemini API',
  ollama: 'Ollama 本地',
  webhook: 'Webhook HTTP',
};

export const FALLBACK_STAGE_LABELS = {
  discussion: '讨论阶段',
  review: '代码审查',
  backend: '后端实现',
  frontend: '前端实现',
  single: '单席位写入',
  worktree: 'Worktree 并行',
};

export const DELIVERY_STATUS_META = {
  pending: ['引用待发送', ''],
  referenced: ['已引用', 'stance-propose'],
  restricted: ['无权读取', 'stance-block'],
  failed: ['发送失败', 'stance-block'],
  unknown: ['结果待核对', 'stance-refine'],
  submitted: ['已提交原图', 'stance-agree'],
};

export const IMAGE_CAP_LABELS = {
  declared: ['识图：已声明', 'ready'],
  protocol: ['识图：协议可传', 'blue'],
  protocol_ready: ['识图：协议可传', 'blue'],
  negotiated: ['识图：运行时协商', 'warn'],
  negotiate: ['识图：运行时协商', 'warn'],
  unsupported: ['识图：暂不支持', ''],
  unknown: ['识图：未知', ''],
};

export const PHASES = {
  intake: { label: '方案起草', tone: 'blue', tip: '输入需求开始讨论，或点右侧「讨论编排」调整参与席位' },
  discussing: { label: '多方讨论中', tone: 'blue', tip: '讨论中发送消息可软插入 / 硬打断 / 补充旁白' },
  debate: { label: '方案答辩', tone: 'amber', tip: '正在多轮答辩，随时可插话或对单个成员下令' },
  synthesis: { label: '汇总定稿', tone: 'blue', tip: '正在收束方案，插话将拦截陈旧定稿' },
  synthesizing: { label: '收敛方案中', tone: 'blue', tip: '正在整理共识与分歧，生成待拍板方案' },
  awaiting_approval: { label: '待用户拍板', tone: 'violet', tip: '请审核下方方案卡片：确认进入代码写入，或否认打回讨论' },
  scope_review: { label: '审查开发范围', tone: 'amber', tip: '审查席位正在判断需要前端、后端或全栈实现' },
  ready: { label: '方案已冻结', tone: 'amber', tip: '方案已确认，点击「开始写代码」或对指定席位派发任务' },
  backend: { label: '后端写入中', tone: 'ok', tip: '正在按定稿编写后端代码' },
  review: { label: '代码审查中', tone: 'amber', tip: '正在核对代码改动和验证结果' },
  frontend: { label: '前端写入中', tone: 'amber', tip: '正在按定稿编写前端代码' },
  single: { label: '单席位写入中', tone: 'ok', tip: '正在按定稿执行代码写入' },
  worktree: { label: '并行 Worktree 写入', tone: 'ok', tip: '多个席位在独立工作树中并行写入代码' },
  merge_conflict: { label: '合并冲突待解决', tone: 'err', tip: '请在工作树解决冲突并提交后，点击「继续合并」' },
  handoff: { label: '阶段交接中', tone: 'amber', tip: '正在等待旧任务确认退出后进入下一阶段，期间仍可发送补充' },
  workflow: { label: '工作流运行中', tone: 'blue', tip: '正在按可编辑工作流画布执行步骤；普通发送仅作补充，请切到「工作流」管理' },
  done: { label: '已完成', tone: 'ok', tip: '本轮已完成，可继续提新需求、单点指令或修订方案' },
  paused: { label: '已暂停', tone: 'err', tip: '可针对暂停成员重试/跳过，或选择继续/修改后端/重新讨论' },
  stopping: { label: '正在停止', tone: 'amber', tip: '已向运行器发送中断信号，等待退出确认' },
};

export function runLabel(run, stepNames) {
  if (run?.workflow_entry_id) {
    return run.workflow_node_name || stepNames?.get(run.workflow_entry_id) || '工作流步骤';
  }
  return ROLES[run?.role] || run?.role || '';
}

export const ROLES = {
  intake: '起草',
  debate: '答辩',
  synthesis: '定稿',
  idea: 'R1 独立想法',
  critique: '互评修订',
  judge: '收敛裁定',
  summary: '方案汇总',
  alignment: '想法对齐',
  scope_review: '范围判定',
  backend: '后端写入',
  review: '代码审查',
  frontend: '前端写入',
  single: '代码写入',
  worktree: '并行写入',
  direct: '定向回复',
  direct_review: '定向审查',
};

export const STANCE_META = {
  propose: ['提案', 'stance-propose'],
  refine: ['修订', 'stance-refine'],
  agree: ['同意', 'stance-agree'],
  block: ['反对', 'stance-block'],
  abstain: ['弃权', ''],
};

export const ACTIVE_RUN_STATUSES = { queued: '排队中', running: '运行中', stopping: '停止中' };

export const RUN_STATUS_LABELS = {
  idle: '空闲',
  queued: '排队中',
  running: '运行中',
  stopping: '停止中',
  waiting_user: '等待答复',
  waiting_human: '等待人工',
  answered: '已回答',
  completed: '已完成',
  succeeded: '已完成',
  cancelled: '已结束',
  failed: '失败',
  interrupted: '已中断',
  needs_review: '待核对',
  skipped: '已跳过',
};

export const WORKFLOW_MODE_LABELS = {
  start: '开始',
  end: '结束',
  single: '单席执行',
  worktree: '并行实现',
  round_robin: '循环讨论',
  review_panel: '审查评审',
  human: '人工确认门',
};

export const LOGIN_LABELS = {
  available: '已连接，登录待确认',
  select_api: '请在 Pi 中配置模型',
  external: '原生配置',
  not_required: '无需登录',
  logged_in: '已登录',
  account_only: '账号已登录，会话待验证',
  session_rejected: '会话授权被拒',
  temporarily_unavailable: '检测暂不可用',
  configured: '已配置认证',
  blocked: '账号受限',
  needs_login: '需登录',
  logging_in: '授权中…',
  quota_exhausted: '额度耗尽',
  missing: '未安装',
  unknown: '待确认',
};

export const SYNC_LABELS = {
  ready: ['就绪', 'ready'],
  needs_login: ['需登录', 'warn'],
  blocked: ['CLI 不可用', 'warn'],
  needs_trust: ['需信任目录', 'warn'],
  unknown: ['待确认', 'warn'],
  pending: ['待同步', 'warn'],
  failed: ['同步失败', 'err'],
};

// ==================== SHARED STATE ====================
export const state = {
  view: 'chat', // 'chat' | 'hub'
  workspaceMode: 'chat', // 'chat' | 'code' | 'workflow'
  codeViewFilter: 'all', // 'all' | 'active'
  focusedCodeSeat: null,
  hubTab: 'accounts', // 'accounts' | 'providers' | 'agents' | 'discover' | 'downloads' | 'library'

  projects: [],
  projectDetails: new Map(), // pid -> project object
  projectChats: new Map(), // pid -> [{ id, title, phase }]
  projectNativeSessions: new Map(), // pid -> { sessions, bindings }
  expandedProjects: new Set(),

  activeProjectId: null,
  activeChatId: null,
  chatData: null, // { chat, members, participants, proposals, bindings, events, runs }
  discussion: null, // GET /api/chats/{id}/discussion
  stageActions: null, // GET /api/chats/{id}/stage-actions
  executionTrace: null, // GET /api/chats/{id}/execution/trace
  pauseState: 'idle', // 'idle' | 'active' | 'stopping' | 'paused' | 'exit_unknown'
  advancingToken: null,
  aligningToken: null,
  skillsCatalog: null, // GET /api/chats/{id}/skills
  answeringQuestions: new Set(),
  questionDrafts: new Map(),
  privateDraftAttachments: new Map(), // `${cid}:${seat}` -> [{ id, name, size_bytes, mime }]
  discoverDirectory: '',
  libraryRoot: null,

  agents: [],
  runners: [],
  providers: [],
  accounts: [],
  clients: [], // GET /api/accounts -> clients[]
  discoveredProfiles: null,
  modelsByAgent: new Map(), // aid -> normalized catalog
  modelsBySeat: new Map(), // `${cid}:${seat}` -> normalized catalog from GET /participants/{seat}/models
  seatModelSerials: new Map(), // `${cid}:${seat}` -> latest request serial (discard stale responses)
  capsByAgent: new Map(), // aid -> { protocol, parameters, models, permissions, image_input }
  sessionsBySeat: new Map(), // `${cid}:${seat}` -> sessions array

  // Composer state
  composerTargets: [], // selected seat IDs
  composerContact: null, // null follows the room, a seat id pins a draft, false selects the team
  composerMode: 'soft', // 'soft' | 'interrupt' | 'note'
  composerVisibility: 'directed', // 'directed' | 'private'
  composerTask: 'direct', // 'direct' | 'write' | 'review'
  composerOptionsOpen: false,

  // Inspector drawer state (closed by default for a clean focused workspace)
  inspectorTab: 'seats', // 'seats' | 'flow' | 'project'
  expandedSeatId: null,
  seatParamScope: 'seat', // 'seat' | 'project'
  manualModelOpen: new Set(),

  // Private drawer state
  privateSeat: null,
  privateData: { runs: [], events: [] },
  privateStream: null,

  // Public SSE & streaming buffers
  chatStream: null,
  sseStatus: 'closed',
  streamBuffers: new Map(), // run_id -> { run_id, actor, tag, role, text, lastTool, toolCount }

  // Rendering caches
  eventNodes: new Map(),
  treeSig: '',
  inspectorSig: '',

  // Drafts, retries, notices
  drafts: new Map(),
  retries: new Map(),
  pendingSend: new Set(),
  readSerial: 0,
  sendNotice: '',
  discovering: false,
};

export const $ = (id) => document.getElementById(id);

export function storage(key, value) {
  try {
    if (value === undefined) return localStorage.getItem(key);
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {
    return null;
  }
  return null;
}

export function toast(message) {
  const box = $('toast');
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => {
    box.hidden = true;
  }, 2800);
}

export async function copyText(text, successMsg = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text);
    toast(successMsg);
  } catch {
    const tmp = document.createElement('textarea');
    tmp.value = text;
    document.body.append(tmp);
    tmp.select();
    document.execCommand('copy');
    tmp.remove();
    toast(successMsg);
  }
}

export function formatTime(value) {
  if (!value) return '';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
}

const EXTRA_TONES = ['violet', 'cyan', 'rose'];

export function seatVisual(seatOrActor, agentMap = null) {
  const boundSeat = typeof seatOrActor === 'object' ? seatOrActor : null;
  const key = String(boundSeat?.id || seatOrActor || 'system');
  const lower = key.toLowerCase();
  const seat = boundSeat || getParticipantById(key);
  const identity = seat?.project_agent_id || seat?.agent_id || key;
  if (identity === key && BRAND[lower]) {
    return { tone: BRAND[lower].tone, svg: BRAND[lower].svg, label: BRAND[lower].name };
  }
  const agent = (agentMap || state.agents).find((a) => a.id === identity);
  if (agent && BRAND[agent.runner] && (['cli', 'local_profile'].includes(agent.source_kind) || agent.source_config?.borrow_runner)) {
    return {
      tone: BRAND[agent.runner].tone,
      svg: BRAND[agent.runner].svg,
      label: seat?.display_tag || agent.name || key,
    };
  }
  let hash = 0;
  for (let i = 0; i < identity.length; i++) hash = (hash * 31 + identity.charCodeAt(i)) >>> 0;
  const tone = EXTRA_TONES[hash % EXTRA_TONES.length];
  const display = seat?.display_tag || agent?.name || key;
  const initial = (display.trim()[0] || 'A').toUpperCase();
  return { tone, svg: null, initial, label: display };
}

export function actorBadgeHtml(seatOrActor, size = '') {
  const v = seatVisual(seatOrActor);
  const sizeCls = size ? ` ${size}` : '';
  const inner = v.svg ? v.svg : escapeHtml(v.initial || 'A');
  return `<span class="actor-badge tone-${v.tone}${sizeCls}">${inner}</span>`;
}

export function normalizeModelsResponse(resp) {
  if (!resp) {
    return {
      source: 'manual',
      status: 'ready',
      client_id: null,
      client_name: '',
      login_account_id: null,
      login_status: null,
      provider_id: null,
      models: [],
      favorites: {},
    };
  }
  const favorites = resp.favorites || {};
  let models = [];
  const listSource = Array.isArray(resp.model_options)
    ? resp.model_options
    : Array.isArray(resp.models)
      ? resp.models
      : null;
  if (listSource) {
    models = listSource.map((m) => ({
      id: m.id,
      name: m.provider && !(m.name || m.id).startsWith(m.provider + '/') ? m.provider + ' · ' + (m.name || m.id) : m.name || m.id,
      ...(m.provider ? { provider: m.provider } : {}),
      efforts: Array.isArray(m.efforts) && m.efforts.length ? m.efforts : ['auto'],
    }));
  } else if (resp.models && typeof resp.models === 'object') {
    models = Object.entries(resp.models).map(([id, effortsObj]) => {
      const keys = effortsObj && typeof effortsObj === 'object' ? Object.keys(effortsObj) : [];
      const ordered = EFFORT_ORDER.filter((k) => k !== 'auto' && keys.includes(k));
      const extras = keys.filter((k) => !EFFORT_ORDER.includes(k)).sort();
      return { id, efforts: ['auto', ...ordered, ...extras] };
    });
  }
  return {
    source: resp.source || 'manual',
    revision: resp.revision || 0,
    status: resp.status || 'ready',
    client_id: resp.client_id || null,
    client_name: resp.client_name || '',
    login_account_id: resp.login_account_id ?? null,
    login_agent_id: resp.login_agent_id ?? null,
    login_input: resp.login_input ?? null,
    login_url: resp.login_url || null,
    provider_name: resp.provider_name || '',
    auth_methods: resp.auth_methods ?? null,
    login_error: resp.login_error || '',
    catalog_error: resp.catalog_error || '',
    catalog_loaded: Boolean(resp.catalog_loaded),
    can_refresh_models: Boolean(resp.can_refresh_models),
    login_status: resp.login_status || null,
    workbuddy_auth: resp.workbuddy_auth,
    provider_id: resp.provider_id || null,
    agent_id: resp.agent_id || null,
    manual_efforts: resp.manual_efforts || ['auto'],
    models,
    favorites,
  };
}

export function getAgentById(aid) {
  return state.agents.find((a) => a.id === aid) || null;
}

export function agentLabel(agent, clientName = agent?.client_name) {
  const name = agent?.name || agent?.id || '';
  clientName ||= state.modelsByAgent.get(agent?.id)?.client_name ||
    state.accounts.find(a => a.id === (agent?.source_config?.account_id || agent?.runner))?.client_name;
  if (!clientName || name.split(' · ', 1)[0].toLowerCase() === clientName.toLowerCase()) return name;
  return [clientName, name].filter(Boolean).join(' · ');
}

// The account selected for a seat can differ from the registered Agent's default.
export function seatIdentity(seat, modelOverride = '') {
  const aid = seat.project_agent_id || seat.agent_id;
  const agent = getAgentById(aid);
  const seatCatalog = state.modelsBySeat.get(`${state.activeChatId}:${seat.id}`);
  const accountId = seat.overrides?.account_id || seat.project_overrides?.account_id;
  const accountName = accountId && state.accounts.find(a => a.id === accountId)?.client_name;
  const catalog = seatCatalog && (!seatCatalog.agent_id || seatCatalog.agent_id === aid)
    ? seatCatalog : state.modelsByAgent.get(aid);
  const client = accountName || catalog?.client_name || agent?.client_name || agent?.name || '';
  const tag = seat.display_tag || seat.id;
  const alias = client.toLowerCase() === tag.toLowerCase() ||
    seat.id.toLowerCase() === tag.toLowerCase().replace(/\s+/g, '-') ? '' : tag;
  const title = [client, alias, '@' + seat.id].filter(Boolean).join(' ');
  const model = modelOverride || seat.overrides?.model || seat.project_overrides?.model || agent?.model;
  const modelName = catalog?.models?.find(m => m.id === model)?.name || model || '默认模型';
  return { title, client, modelName };
}

export function nativePermissionLabel(agent) {
  if (agent?.source_kind === 'custom_cli' && ['pi', 'opencode', 'qwen', 'aider'].includes(agent.source_config?.adapter)) {
    return '权限与命令';
  }
  if (['gpt', 'claude'].includes(agent?.runner) && ['cli', 'local_profile'].includes(agent.source_kind) && !agent.source_config?.borrow_runner) {
    return '权限与 Fast';
  }
  return ['cli', 'local_profile', 'acp'].includes(agent?.source_kind) || agent?.source_config?.borrow_runner ? '原生权限' : '';
}

export function hasNativePermissions(seatId) {
  const seat = getParticipantById(seatId);
  const agent = getAgentById(seat?.project_agent_id || seat?.agent_id);
  return Boolean(seat && nativePermissionLabel(agent));
}

export function getParticipantById(seatId) {
  return state.chatData?.participants?.find((p) => p.id === seatId) || null;
}

export function openModal(html, onBind) {
  const dialog = $('modal-dialog');
  dialog.innerHTML = html;
  $('modal-backdrop').hidden = false;
  if (onBind) onBind(dialog);
  const first = dialog.querySelector('input:not([type="checkbox"]), textarea, select');
  if (first) first.focus();
}

export function closeModal() {
  $('modal-backdrop').hidden = true;
  $('modal-dialog').innerHTML = '';
}

export function setDrawers({ nav = false, inspector = false } = {}) {
  document.body.classList.toggle('nav-open', nav);
  document.body.classList.toggle('inspector-open', inspector);
  $('scrim').hidden = !(nav || inspector);
  $('btn-toggle-inspector')?.classList.toggle('active', inspector);
}

export function updateNotices() {
  const bar = $('notice-bar');
  const msg = state.sendNotice;
  bar.textContent = msg;
  bar.hidden = !msg;
}

export function getActiveRuns(runs) {
  return (runs || []).filter((r) => Object.hasOwn(ACTIVE_RUN_STATUSES, r.status));
}

export function waitReasonHtml(reason) {
  const tone = reason.severity === 'error' ? 'err' : reason.severity === 'warning' ? 'warn' : 'info';
  const where = [reason.node_name, reason.seat && '@' + reason.seat, reason.task_id && '派发 #' + reason.task_id]
    .filter(Boolean).join(' · ');
  return `<div class="wait-reason ${tone}" data-wait-code="${escapeHtml(reason.code)}">
    <div><strong>${escapeHtml(reason.label)}</strong> <span>${escapeHtml(where)}</span></div>
    ${escapeHtml([reason.message, reason.action].filter(Boolean).join(' '))}
    ${reason.detail ? `<details data-pane-tools-key="wait-${escapeHtml(reason.task_id || reason.code)}"><summary>查看详情</summary><pre>${escapeHtml(reason.detail)}</pre></details>` : ''}
  </div>`;
}

export function reviewDecisionButtonsHtml(decision) {
  if (!decision) return '';
  return decision.actions.map(({ command, label }, index) =>
    `<button type="button" class="btn ${index === 0 ? 'btn-primary' : 'btn-secondary'} btn-sm" data-review-command="${escapeHtml(command)}" data-review-run="${escapeHtml(decision.run_id)}">${escapeHtml(label)}</button>`
  ).join('');
}

export function pendingSupplementLabel(decision) {
  return decision ? '补充已保存，等待处理审查意见' : '补充已保存，待带入下一次请求';
}

export function supplementWithdrawalButton(item) {
  if (!item?.withdrawable || item.sending || item.withdrawn || item.superseded) return '';
  return `<button type="button" class="link-btn" data-withdraw-supplement="${escapeHtml(item.id)}"
    aria-label="撤回 #${escapeHtml(item.id)} 尚未投递的补充" title="只撤回尚未投递的部分，不影响已经发出的请求">撤回</button>`;
}

export function supplementDeliveryIndex(runs, pending, contractId, workflowActive, ledger) {
  const sent = new Set();
  for (const run of runs) {
    if (run.visibility === 'private' || run.invoked_ms == null) continue;
    for (const id of run.supplement_ids || []) sent.add(id);
  }
  const waiting = new Set(pending.map((message) => message.id));
  const receipts = new Map((ledger || []).map(item => [item.id,item]));
  return (event) => {
    if (!['user_interjection', 'workflow_seat_note'].includes(event.event_type)) return '';
    const id = event.seq || event.id;
    const receipt = receipts.get(id);
    if (event.withdrawn || receipt?.withdrawn) return 'withdrawn';
    if (receipt?.superseded) return 'superseded';
    if (waiting.has(id)) return receipt?.sending ? 'sending' : 'pending';
    if (sent.has(id) || receipt?.recipients?.length) return 'delivered';
    // A new run must not make all historical notes appear to be pending again.
    if (ledger) return '';
    return workflowActive || (contractId && id > contractId) ? 'pending' : '';
  };
}

export function supplementRecipients(runs, ledger = [], pending = []) {
  const seats = new Map();
  const runStatus = new Map();
  for (const run of runs) {
    if (run.visibility === 'private') continue;
    runStatus.set(run.id, run.status);
    if (run.invoked_ms == null) continue;
    const seat = run.participant_id || run.actor;
    if (!seat) continue;
    const status = ['invalid_result','stale_review'].includes(run.marker) ? 'failed'
      : ['completed','succeeded'].includes(run.status) ? 'replied'
      : ['failed','interrupted','skipped','cancelled','needs_review'].includes(run.status) ? 'failed' : 'included';
    for (const id of run.supplement_ids || []) {
      if (!seats.has(id)) seats.set(id, new Map());
      seats.get(id).set(seat, {seat, status, run_id:run.id, run_status:run.status});
    }
  }
  const byMessage = new Map(Array.from(seats, ([id, entries]) => [id, Array.from(entries.values())]));
  for (const item of ledger) {
    byMessage.set(item.id, item.recipients.map(r => ({...r, run_status:r.run_status || runStatus.get(r.run_id),
      node_name:r.node_name || (r.context_only || r.previous ? '' : item.target_name)})));
  }
  for (const {id, targets, node_name} of pending) {
    const entries = byMessage.get(id) || [];
    for (const entry of entries) {
      if (entry.status === 'failed') entry.retry = !entry.context_only && !entry.previous &&
        (!targets?.length || targets.includes(entry.seat));
    }
    for (const seat of targets || []) {
      if (!entries.some(r => r.seat === seat && !r.context_only && !r.previous)) entries.push({seat, status:'pending', node_name});
    }
    byMessage.set(id, entries);
  }
  return byMessage;
}

export function supplementReceiptBadges(deliveryStatus, recipients, decision) {
  if (deliveryStatus === 'superseded') {
    return '<span class="pill" title="重试只带最新一条补充。如需再次发送，请重新输入。">仅保留记录</span>';
  }
  if (!['pending', 'delivered', 'withdrawn', 'sending'].includes(deliveryStatus)) return '';
  const sending = deliveryStatus === 'sending';
  const sendingBadge = '<span class="pill stance-propose">发送中，等待回执</span>';
  const withdrawn = deliveryStatus === 'withdrawn';
  if (!recipients?.length) {
    if (withdrawn) return '<span class="pill">已撤回</span>';
    if (sending) return sendingBadge;
    return deliveryStatus === 'pending'
      ? `<span class="pill stance-refine">${pendingSupplementLabel(decision)}</span>`
      : '<span class="pill stance-propose">已加入请求</span>';
  }
  const badges = recipients.map(({seat, status, run_id, run_status, retry, node_name, context_only, previous}) => {
    if (withdrawn && status === 'pending') status = 'withdrawn';
    let label = {pending:'等待投递', sending:'发送中', included:'已加入请求', replied:'已回复', withdrawn:'已撤回'}[status];
    let cls = status === 'withdrawn' ? '' : status === 'pending' ? 'stance-refine' : status === 'replied' ? 'stance-agree' : 'stance-propose';
    if (context_only) cls = 'stance-propose';
    if (status === 'failed') {
      const resend = deliveryStatus === 'pending' && retry !== false;
      const interrupted = ['interrupted', 'cancelled'].includes(run_status);
      if (interrupted) label = '请求已中断';
      else if (['completed', 'succeeded'].includes(run_status)) label = '回复未通过校验';
      else label = resend ? '未获回复' : '请求失败';
      if (resend) label += '，待重送';
      cls = interrupted || resend ? 'stance-refine' : 'stance-block';
    }
    const title = status === 'withdrawn' ? '不会再自动投递，已经发出的请求不受影响'
      : status === 'sending' ? '正在发送，等待客户端回执'
      : run_id ? '派发 #' + run_id + (context_only ? ' · 仅作为这一步的参考资料' : '') + ' · 投递记录无法确认是否逐条阅读'
      : '等待该席位的下一次请求';
    const scope = [previous && '上次运行', node_name, context_only && '仅供参考', label].filter(Boolean).join(' · ');
    return `<span class="pill ${cls}" title="${escapeHtml(title)}">@${escapeHtml(seat)} · ${escapeHtml(scope)}</span>`;
  }).join('');
  if (sending && !recipients.some(r => r.status === 'sending')) return badges + sendingBadge;
  if (withdrawn && !recipients.some(r => ['pending','withdrawn'].includes(r.status))) {
    return badges + '<span class="pill">已撤回后续投递</span>';
  }
  if (deliveryStatus === 'pending' && recipients.every(r => r.context_only || r.previous)) {
    return badges + `<span class="pill stance-refine">${pendingSupplementLabel(decision)}</span>`;
  }
  return badges;
}

export function attachmentReceiptBadges(deliveries, deliveryStatus) {
  const bySeat = new Map();
  for (const d of deliveries) {
    if (!bySeat.has(d.participant_id)) bySeat.set(d.participant_id, []);
    let [label, cls] = DELIVERY_STATUS_META[d.status] || [d.status, ''];
    if (d.status === 'pending' && ['superseded','withdrawn'].includes(deliveryStatus)) label = '未发送';
    if (d.status === 'referenced') label = '已附资料编号';
    if (d.status === 'failed') label = '引用失败';
    const interrupted = ['interrupted', 'cancelled'].includes(d.run_status);
    if (d.status === 'interrupted' || (d.status === 'failed' && interrupted)) {
      label = '请求已中断';
      cls = 'stance-refine';
    }
    const outcome = interrupted ? '请求已中断' : d.run_status === 'failed' ? '请求失败' : '';
    const detail = [d.run_id && '派发 #' + d.run_id, label, d.status === 'referenced' && outcome,
      d.error || d.detail].filter(Boolean).join(' · ');
    bySeat.get(d.participant_id).push({id:d.run_id, label, cls, detail:escapeHtml(detail)});
  }
  return Array.from(bySeat, ([seat, attempts]) => {
    attempts.sort((a, b) => b.id - a.id);
    const latest = attempts[0];
    const badge = `<span class="pill ${latest.cls}" title="${latest.detail}">@${escapeHtml(seat)} · ${escapeHtml(latest.label)}</span>`;
    if (attempts.length === 1) return badge;
    return `<details style="overflow-wrap:anywhere"><summary style="cursor:pointer">${badge} · ${attempts.length} 次记录</summary>
      ${attempts.map(a => `<div>${a.detail}</div>`).join('')}</details>`;
  }).join('');
}

export function showPausedRunControls(chat, run) {
  if (chat.phase !== 'paused' || !run || chat.review_decision) return false;
  return !run.review_action_required || run.role !== 'review' || !Object.hasOwn(chat, 'review_decision');
}

export function runActions(run) {
  const none = { retry: false, skip: false, to: null };
  if (!run) return none;
  const chat = state.chatData.chat;
  if (chat.phase === 'paused' && chat.review_decision?.run_id === run.id) {
    return { ...none, reviewDecision: chat.review_decision };
  }
  if (state.chatData.runs.some((r) => r.retry_of === run.id)) return none;
  const active = Object.hasOwn(ACTIVE_RUN_STATUSES, run.status);
  const retry = ['failed', 'interrupted', 'needs_review'].includes(run.status) && !run.review_action_required;
  if (!active && !retry) return none;
  if (run.round_id && !state.discussion?.rounds?.some((r) =>
    r.id === run.round_id && ['running', 'synthesizing', 'interrupting'].includes(r.status))) return none;
  if (chat.discussion_configured && (['backend', 'review', 'frontend'].includes(run.role) || run.stage_no != null)) {
    const stage = chat.stage_recovery;
    if (stage?.run_id !== run.id) return none;
    return { retry, skip: false, to: stage.target !== stage.seat ? stage.target : null };
  }
  if (run.role === 'scope_review' && !(chat.phase === 'awaiting_approval' &&
      state.chatData.proposals?.some((p) => p.status === 'pending' && p.event_id === run.source_id))) return none;
  const debate = !run.participant_id && run.role === 'debate';
  return { retry, skip: debate || ['idea', 'critique', 'judge'].includes(run.role), to: null };
}

export function buildResumeCommand(runner, nativeId, project, launchers, accountId) {
  const quote = (value) => "'" + value.replace(/'/g, "''") + "'";
  const cd = `Set-Location -LiteralPath ${quote(project.path)} -ErrorAction Stop; `;
  const fallback = { gpt: 'codex', antigravity: 'agy' };
  const argv = launchers?.[runner]?.length ? [...launchers[runner]] : [fallback[runner] || runner];
  const projectId = project.members?.find((m) => m.runner === 'gemini')?.native_project_id;
  if (runner === 'antigravity' && projectId) argv.push('--project', projectId);
  argv.push(runner === 'gpt' ? 'resume' : runner === 'antigravity' ? '--conversation' : '--resume', nativeId);
  const command = '& ' + argv.map(quote).join(' ');
  const account = state.accounts.find((a) => a.id === accountId);
  if (!account?.config_dir) return cd + command;
  const variable = { gpt: 'CODEX_HOME', claude: 'CLAUDE_CONFIG_DIR', gemini: 'GEMINI_CLI_HOME' }[runner];
  return cd + `& { $previousProfile = $env:${variable}; try { $env:${variable} = ${quote(account.config_dir)}; ${command} } finally { $env:${variable} = $previousProfile } }`;
}

// ==================== STREAM CLEANING & TOOL SUMMARY ====================
const PROTOCOL_MARKERS_RE =
  /\[\[(?:TOOL\s+\{[\s\S]*?\}|(?:WORKFLOW_RESULT|COORDINATE)\s+\{[\s\S]*?\}|READ_MESSAGE\s+\d+\s+\d+|LIST_MESSAGES\s+\d+|LIST_LIBRARY\s+\d+|READ_LIBRARY\s+\S+\s+\d+\s+\d+|DOWNLOAD_LIBRARY\s+\S+|STANCE:[^\]]+|SCOPE:[^\]]+|ASK_USER|IMPLEMENTED|APPROVED|CHANGES_REQUESTED|PLAN_READY|CONSENSUS|DEBATE_MORE)\]\]/g;
const TRAILING_PROTOCOL_RE =
  /\[\[(?:TOOL\b[\s\S]*|(?:WORKFLOW_RESULT|COORDINATE)\b[\s\S]*|READ_MESSAGE[\s\S]*|LIST_MESSAGES[\s\S]*|LIST_LIBRARY[\s\S]*|READ_LIBRARY[\s\S]*|DOWNLOAD_LIBRARY[\s\S]*|STANCE:[^\]]*|SCOPE:[^\]]*|ASK_USER|IMPLEMENTED|APPROVED|CHANGES_REQUESTED|PLAN_READY|CONSENSUS|DEBATE_MORE)?$/;

export function cleanStreamText(raw) {
  if (typeof raw !== 'string' || !raw) return '';
  let text = raw.replace(PROTOCOL_MARKERS_RE, '');
  text = text.replace(TRAILING_PROTOCOL_RE, '');
  // Hide a bare trailing single "[" that may start a protocol tag mid-stream.
  text = text.replace(/\[$/, '');
  return text.replace(/\n{3,}/g, '\n\n').trim();
}

// These update status on the user's original message, never the run's tool stream.
export const DELIVERY_RECEIPTS = new Set([
  'liaison_accepted', 'liaison_uncertain', 'mention_pending', 'mention_sending', 'mention_accepted', 'mention_uncertain',
]);

export function chatTimelineEvents(events, runs) {
  const workflowRuns = new Set(runs.filter(r => r.workflow_entry_id).map(r => r.id));
  for (const e of events) {
    if (e.run_id && (['workflow_tool', 'workflow_result'].includes(e.event_type) ||
        (e.event_type === 'member_status' && e.text?.startsWith('已派发工作流步骤')))) {
      workflowRuns.add(e.run_id);
    }
  }
  return events.filter((e, i) =>
    !['delta', 'reasoning_delta', 'review_read'].includes(e.kind) &&
    !(e.kind === 'system' && e.event_type === 'control' &&
      events[i - 1]?.kind === 'control' && events[i - 1].text === e.text) &&
    !(e.kind === 'progress' && e.event_type === 'member_status' && e.text?.startsWith('已派发 ')) &&
    !['workflow_status', 'workflow_tool', 'question_joined', 'native_approval_answer'].includes(e.event_type) &&
    !DELIVERY_RECEIPTS.has(e.event_type) &&
    !(workflowRuns.has(e.run_id) && (e.kind === 'tool' || (e.kind === 'progress' && e.event_type === 'member_status')))
  );
}

export function nativeApprovalHtml(event, answer, runStatus, submitting = false) {
  const id = Number(event.seq || event.id);
  const actor = event.author_id || event.actor;
  const canAnswer = !answer && runStatus === 'running';
  const legacy = canAnswer && !Object.hasOwn(event, 'native_approval');
  let request = event.native_approval;
  let detail = String(event.text || '').replace(/^原生客户端请求确认 · /, '');
  const hint = `\n回复 /回答 #${id} 选项编号`;
  if (detail.endsWith(hint)) {
    const body = detail.slice(0, -hint.length);
    if (legacy) {
      const [title, ...lines] = body.split(/\r?\n/);
      const options = lines.map((line, i) => {
        const prefix = `${i + 1}. `;
        return line.startsWith(prefix) ? line.slice(prefix.length) : '';
      });
      if (options.length && options.every(label => label.trim())) request = { detail: title, options };
    } else {
      detail = body;
    }
  }
  const active = canAnswer && request?.options?.length > 0;
  const caption = answer ? `已选择第 ${answer.text} 项` : active || legacy ? '待你确认' : '已失效';
  const buttons = active ? request.options.map((label, i) =>
    `<button type="button" class="btn btn-secondary btn-sm" data-native-question="${id}" data-native-seat="${escapeHtml(actor)}" data-native-choice="${i + 1}" ${submitting ? 'disabled' : ''}>${escapeHtml(label)}</button>`
  ).join(' ') : '';
  return `<div class="question-card-head"><strong>${escapeHtml(event.author_tag || actor)} · 原生权限确认</strong>
    <span class="pill">${escapeHtml(caption)}</span><button type="button" class="btn btn-secondary btn-xs" data-seat-permissions="${escapeHtml(actor)}">修改权限</button><span class="msg-right-meta">#${id} · ${escapeHtml(formatTime(event.created_at))}</span></div>
    <div class="question-card-body"><div class="md-body" style="white-space:pre-wrap">${escapeHtml(active ? request.detail : detail)}</div>
    ${buttons ? `<div class="question-reply-foot">${buttons}</div>` : ''}</div>`;
}

const TOOL_LABELS = {
  write_file: '写入文件',
  Write: '写入文件',
  apply_patch: '局部修改',
  Edit: '局部修改',
  file_change: '文件变更',
  mcp__workbenchskills__browse_skill: '浏览 Skill',
  read_file: '读取文件',
  Read: '读取文件',
  glob: '查找文件',
  Glob: '查找文件',
  grep: '检索代码',
  Grep: '检索代码',
  command_execution: '执行命令',
  Bash: '执行命令',
  run_command: '执行命令',
  run_shell_command: '执行命令',
  commandExecution: '执行命令',
  exec_command: '执行命令',
  web_search: '网络检索',
  mcp_tool_call: 'MCP 调用',
};

const TOOL_STATUS_LABELS = {
  started: '已开始',
  done: '完成',
  completed: '完成',
  success: '完成',
  ok: '完成',
  error: '失败',
  failed: '失败',
  denied: '已拒绝',
  declined: '已拒绝',
  cancelled: '已取消',
  canceled: '已取消',
  interrupted: '已中断',
  active: '执行中',
  running: '执行中',
  in_progress: '执行中',
  pending: '等待中',
  called: '调用',
};

function formatToolStatus(raw) {
  const s = String(raw || '').trim();
  return TOOL_STATUS_LABELS[s.toLowerCase()] || s;
}

export function parseToolEvent(text, receipt = null) {
  if (receipt && typeof receipt === 'object') {
    const op = receipt.name || 'tool';
    const paths = Array.isArray(receipt.paths) ? receipt.paths.filter((p) => typeof p === 'string' && p) : [];
    const status = formatToolStatus(receipt.status);
    const target = paths.length ? paths.join(', ') : '';
    return {
      op,
      label: TOOL_LABELS[op] || op,
      command: typeof receipt.command === 'string' ? receipt.command : '',
      target,
      paths,
      status,
      raw: String(text || `${op} · ${status}`).trim(),
    };
  }
  const raw = String(text || '').trim();
  const parts = raw.split(/\s*·\s*/).filter(Boolean);
  const op = parts[0] || 'tool';
  let target = '';
  let status = '';
  if (parts.length >= 3) {
    target = parts.slice(1, -1).join(' · ');
    status = formatToolStatus(parts[parts.length - 1]);
  } else if (parts.length === 2) {
    if (/^(完成|调用|返回|失败|ERROR|DONE|ACTIVE|started|completed|success|failed|in_progress|pending)$/i.test(parts[1])) {
      status = formatToolStatus(parts[1]);
    } else {
      target = parts[1];
    }
  }
  const paths = target && /[./\\]/.test(target) && target.length <= 160 ? [target] : [];
  return {
    op,
    label: TOOL_LABELS[op] || op,
    target,
    paths,
    status,
    raw,
  };
}

export function summarizeToolEvents(events) {
  const counts = new Map();
  const files = [];
  const fileSet = new Set();
  let latest = null;
  for (const ev of events || []) {
    const parsed = parseToolEvent(ev.text, ev.tool_receipt);
    latest = parsed;
    counts.set(parsed.label, (counts.get(parsed.label) || 0) + 1);
    for (const p of parsed.paths || []) {
      if (!fileSet.has(p) && p.length <= 160) {
        fileSet.add(p);
        files.push(p);
      }
    }
  }
  const summaryText = [...counts.keys()].slice(0, 4).join(' · ');
  const total = (events || []).length;
  const latestText = latest
    ? [latest.label, latest.target || latest.status].filter(Boolean).join(' · ')
    : '';
  return {
    total,
    summaryText,
    headline: [summaryText, counts.size === 1 && latest?.status, `${total} 条状态记录`].filter(Boolean).join(' · '),
    latestText,
    files,
    counts,
  };
}

export function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n < 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function isRasterMime(mime) {
  return ['image/png', 'image/jpeg', 'image/gif', 'image/webp'].includes(String(mime || '').toLowerCase());
}

export function extractChangedFiles(events) {
  const files = [];
  const seen = new Set();
  for (const ev of events || []) {
    const text = String(ev.text || '');
    if (ev.event_type === 'exec_report') {
      const m = text.match(/改动文件[：:]\s*([^\n]+)/);
      if (m) {
        for (const item of m[1].split(/[、,，\s]+/)) {
          const clean = item.trim().replace(/^`+|`+$/g, '');
          if (clean && clean !== '无' && !seen.has(clean)) {
            seen.add(clean);
            files.push(clean);
          }
        }
      }
    } else if (ev.kind === 'tool') {
      const p = parseToolEvent(text, ev.tool_receipt);
      const isWriteOp = ['write_file', 'apply_patch', 'Write', 'Edit', 'file_change'].includes(p.op);
      if (isWriteOp) {
        for (const fp of p.paths || []) {
          if (fp && !seen.has(fp)) {
            seen.add(fp);
            files.push(fp);
          }
        }
      }
    }
  }
  return files;
}
