'use strict';

import { api, openSseStream, uploadDraftFiles } from './api.js';
import { bindLocalControls, codexQuotaHtml, localLoginControls, localRefreshButton, readCodexQuota, resumeLoginButton } from './hub.js';
import {openNativeLoginDialog} from './login_dialog.js';
import { openAttachmentPreviewModal, openForwardModal, openProjectLibraryModal } from './library.js';
import { escapeHtml, renderMarkdown } from './markdown.js';
import { bindRoundLimit, roundLimitField } from './round_limit.js';
import { workflowSettings, setWorkflowReviewer, routeSeatOptions, saveWorkflowDefault } from './workflow_canvas.js';
import {
  $,
  ACTIVE_RUN_STATUSES,
  DELIVERY_STATUS_META,
  EFFORT_LABELS,
  FALLBACK_STAGE_LABELS,
  LOGIN_LABELS,
  ROLES,
  runLabel,
  RUN_STATUS_LABELS,
  SOURCE_KIND_LABELS,
  actorBadgeHtml,
  agentLabel,
  seatIdentity,
  buildResumeCommand,
  closeModal,
  copyText,
  formatBytes,
  formatTime,
  getAgentById,
  getParticipantById,
  normalizeModelsResponse,
  nativeApprovalHtml,
  nativePermissionLabel,
  runActions,
  openModal,
  setDrawers,
  state,
  toast,
} from './state.js';

const seatCatalogErrors = new Map();
const manualModels = new Map();
let scopeOwner = '';
const privateTexts = new Map();
const privateUploads = new Set();
const privateDraftKey = () => state.activeChatId && state.privateSeat ? `${state.activeChatId}:${state.privateSeat}` : '';
let privateSession = 0;
let privateRefresh = null;
let privateRefreshTimer = null;

let hooks = {
  onPrivateSeatChanged: () => {},
  onTargetSeat: () => {},
  onRefreshChat: async () => {},
  onRefreshSources: async () => {},
  onRunAction: async () => {},
  onEditProject: () => {},
  onEditAgent: () => {},
  onOpenHub: () => {},
  onOpenSkills: () => {},
  onEditWorkflow: () => {},
  onLoadModels: async () => {},
};

/**
 * Fetch effective model catalog for a chat participant (GET /api/chats/{cid}/participants/{seat}/models),
 * discarding any stale/late response if the user already switched source or chat.
 */
export async function loadSeatModels(cid, seatId, { force = false, discover = false } = {}) {
  if (!cid || !seatId) return null;
  const key = `${cid}:${seatId}`;
  const nextSerial = Symbol(key); // 即便切群清空请求表，旧响应也不会撞上新请求。
  state.seatModelSerials.set(key, nextSerial);
  if (force) state.modelsBySeat.delete(key);
  seatCatalogErrors.delete(key);
  try {
    const resp = await api.getParticipantModels(cid, seatId);
    if (state.seatModelSerials.get(key) !== nextSerial || state.activeChatId !== cid) {
      return null; // Stale response from an earlier source/chat — discard cleanly.
    }
    let norm = normalizeModelsResponse(resp);
    if (discover && norm.can_refresh_models && !norm.catalog_loaded && !norm.workbuddy_auth) {
      try {
        const catalog = normalizeModelsResponse(await api.refreshAgentModels(norm.agent_id));
        if (state.seatModelSerials.get(key) !== nextSerial || state.activeChatId !== cid) return null;
        state.modelsByAgent.set(norm.agent_id, catalog);
        norm = normalizeModelsResponse(await api.getParticipantModels(cid, seatId));
      } catch (err) { toast(err.message); }
      if (state.seatModelSerials.get(key) !== nextSerial || state.activeChatId !== cid) return null;
    }
    state.modelsBySeat.set(key, norm);
    return norm;
  } catch (err) {
    if (state.seatModelSerials.get(key) === nextSerial && state.activeChatId === cid) {
      seatCatalogErrors.set(key, err.message || '模型目录加载失败');
    }
    return null;
  } finally {
    if (state.seatModelSerials.get(key) === nextSerial) {
      state.seatModelSerials.delete(key);
      if (state.activeChatId === cid && state.inspectorTab === 'seats') {
        renderInspector(true);
      }
    }
  }
}

export async function refreshActiveSeatModels({ force = false } = {}) {
  const cid = state.activeChatId;
  if (!cid) return;
  const targetSeats = [];
  if (state.expandedSeatId) targetSeats.push(state.expandedSeatId);
  else {
    for (const p of state.chatData?.participants || []) {
      if (state.modelsBySeat.has(`${cid}:${p.id}`)) targetSeats.push(p.id);
    }
  }
  await Promise.all(targetSeats.map((sid) => loadSeatModels(cid, sid, { force })));
}

export function initInspector(callbacks) {
  hooks = { ...hooks, ...callbacks };
  document.querySelectorAll('.ins-tab').forEach((btn) => {
    btn.onclick = () => switchInspectorTab(btn.dataset.tab);
  });
  $('btn-close-inspector')?.addEventListener('click', () => setDrawers({}));

  // Private Whisper Drawer bindings
  $('btn-private-close').onclick = closePrivateDrawer;
  $('btn-private-sessions').onclick = async () => {
    if (!state.activeChatId || !state.privateSeat) return;
    try {
      await api.mutateParticipantSession(state.activeChatId, state.privateSeat, {
        channel: 'private',
        action: 'new',
      });
      toast('已开启全新私聊原生会话');
      await refreshPrivateDrawer();
    } catch (err) {
      toast(err.message);
    }
  };
  const privInput = $('private-input');
  const privAttachBtn = $('btn-private-attach');
  const privFileInput = $('private-file-input');
  const privForm = $('private-form');

  const getPrivateDrafts = (key = privateDraftKey()) => state.privateDraftAttachments.get(key) || [];
  const setPrivateDrafts = (list, k = privateDraftKey()) => {
    if (!k) return;
    if (list.length) state.privateDraftAttachments.set(k, list);
    else state.privateDraftAttachments.delete(k);
  };
  const updatePrivateSendBtn = () => {
    const key = privateDraftKey();
    $('btn-private-send').disabled = !key || state.pendingSend.has(key) || privateUploads.has(key) ||
      (!privInput.value.trim() && !getPrivateDrafts().length);
    privAttachBtn.disabled = privateUploads.has(key);
  };
  const renderPrivateDraftBar = () => {
    const bar = $('private-attachments');
    if (!bar) return;
    const list = getPrivateDrafts();
    bar.hidden = !list.length;
    if (!list.length) {
      bar.innerHTML = '';
      updatePrivateSendBtn();
      return;
    }
    bar.innerHTML = list
      .map(
        (item) => `<span class="att-chip">
          <span class="att-chip-name" title="${escapeHtml(item.name || item.id)}">${escapeHtml(item.name || item.id)}</span>
          <span class="att-chip-size mono">${escapeHtml(formatBytes(item.size ?? item.size_bytes))}</span>
          <button type="button" class="att-chip-del" data-priv-att-del="${escapeHtml(item.id)}" aria-label="移除附件">✕</button>
        </span>`,
      )
      .join('');
    bar.querySelectorAll('[data-priv-att-del]').forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.privAttDel;
        const cur = getPrivateDrafts();
        const item = cur.find((x) => x.id === id);
        setPrivateDrafts(cur.filter((x) => x.id !== id));
        renderPrivateDraftBar();
        if (item && !item.fromLibrary && state.activeChatId) {
          try {
            await api.deleteChatAttachment(state.activeChatId, id);
          } catch {
            /* Best effort cleanup for draft. */
          }
        }
      };
    });
    updatePrivateSendBtn();
  };
  const uploadPrivateFiles = async (fileList) => {
    if (!state.activeChatId || !state.privateSeat || !fileList?.length) return;
    const key = privateDraftKey();
    const cid = state.activeChatId;
    if (privateUploads.has(key)) return toast('请等这批附件上传完成');
    privateUploads.add(key);
    updatePrivateSendBtn();
    try {
      await uploadDraftFiles(cid, fileList, () => getPrivateDrafts(key), list => {
        setPrivateDrafts(list, key);
        if (key === privateDraftKey()) renderPrivateDraftBar();
      }, toast);
    } finally {
      privateUploads.delete(key);
      if (key === privateDraftKey()) renderPrivateDraftBar();
    }
  };
  hooks._renderPrivateDraftBar = renderPrivateDraftBar;

  privAttachBtn?.addEventListener('click', () => privFileInput?.click());
  privFileInput?.addEventListener('change', () => {
    if (privFileInput.files?.length) void uploadPrivateFiles(Array.from(privFileInput.files));
    privFileInput.value = '';
  });
  privForm?.addEventListener('dragover', (e) => {
    e.preventDefault();
    privForm.classList.add('drag-over');
  });
  privForm?.addEventListener('dragleave', () => privForm.classList.remove('drag-over'));
  privForm?.addEventListener('drop', (e) => {
    e.preventDefault();
    privForm.classList.remove('drag-over');
    if (e.dataTransfer?.files?.length) void uploadPrivateFiles(Array.from(e.dataTransfer.files));
  });
  privInput.addEventListener('paste', (e) => {
    const files = Array.from(e.clipboardData?.files || []);
    if (files.length) {
      e.preventDefault();
      void uploadPrivateFiles(files);
    }
  });

  privInput.oninput = updatePrivateSendBtn;
  privInput.onkeydown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      if (!$('btn-private-send').disabled) privForm.requestSubmit();
    }
  };
  privForm.onsubmit = async (e) => {
    e.preventDefault();
    const original = privInput.value;
    const text = original.trim();
    const key = privateDraftKey();
    const drafts = getPrivateDrafts();
    if ((!text && !drafts.length) || !key || state.pendingSend.has(key) || privateUploads.has(key)) return;
    state.pendingSend.add(key);
    $('btn-private-send').disabled = true;
    try {
      const payload = {text, visibility: 'private'};
      if (drafts.length) payload.attachment_ids = drafts.map((x) => x.id);
      const fingerprint = JSON.stringify(payload);
      const retry = state.retries.get(key);
      const clientId = retry?.fingerprint === fingerprint ? retry.clientId : crypto.randomUUID();
      state.retries.set(key, {fingerprint, clientId});
      payload.client_request_id = clientId;
      await api.sendParticipantCommand(state.activeChatId, state.privateSeat, payload);
      state.retries.delete(key);
      if (privateTexts.get(key) === original) privateTexts.delete(key);
      setPrivateDrafts(getPrivateDrafts(key).filter(x => !drafts.includes(x)), key);
      if (privateDraftKey() !== key) return;
      if (privInput.value === original) privInput.value = '';
      renderPrivateDraftBar();
      await refreshPrivateDrawer();
    } catch (err) {
      toast('私聊发送未确认：' + err.message);
    } finally {
      state.pendingSend.delete(key);
      updatePrivateSendBtn();
    }
  };
}

export function switchInspectorTab(tab) {
  state.inspectorTab = tab === 'runs' ? 'project' : tab;
  document.querySelectorAll('.ins-tab').forEach((btn) => {
    const active = btn.dataset.tab === state.inspectorTab;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', String(active));
  });
  renderInspector(true);
}

export function renderInspector(force = false) {
  const body = $('inspector-body');
  if (!body) return;

  const proj = state.projectDetails.get(state.activeProjectId);
  const expandedKey = state.activeChatId && state.expandedSeatId ? `${state.activeChatId}:${state.expandedSeatId}` : '';
  if (expandedKey !== scopeOwner) {
    scopeOwner = expandedKey;
    state.seatParamScope = 'seat';
  }
  const panel = JSON.stringify([state.activeChatId, state.inspectorTab, expandedKey, state.seatParamScope]);
  if (body.dataset.panel === panel && body.contains(document.activeElement) &&
      (!force || document.activeElement.matches('input[type="text"], input[type="number"]'))) return;
  body.dataset.panel = panel;
  const expandedSeatCat = expandedKey ? state.modelsBySeat.get(expandedKey) : null;
  const projectSeats = state.inspectorTab === 'project' ? (state.chatData?.participants || []).map(projectSeatHtml) : [];
  const flow = state.inspectorTab === 'flow' ? workflowSettings() : null;
  const sig = JSON.stringify(state.inspectorTab === 'flow' ? [
    panel, proj?.id, flow, state.chatData?.participants?.map((p) => [p.id, seatIdentity(p).title]),
    state.discussion && { ...state.discussion, rounds: undefined },
  ] : [
    state.activeChatId,
    state.inspectorTab,
    state.expandedSeatId,
    state.seatParamScope,
    [...state.manualModelOpen].sort(),
    state.seatModelSerials.has(expandedKey),
    seatCatalogErrors.get(expandedKey),
    expandedSeatCat?.client_name,
    expandedSeatCat?.login_account_id,
    expandedSeatCat?.status,
    expandedSeatCat?.models?.map((m) => [m.id, m.efforts]),
    proj?.id,
    projectSeats,
    state.chatData?.chat?.phase,
    state.chatData?.participants,
    state.discussion,
    state.chatData?.runs?.map((r) => [r.id, r.status, r.model_used]),
    state.agents.map((a) => [a.id, a.name, a.client_name, a.model, a.effort]),
    state.accounts.map((a) => [a.id, a.status, a.detail, a.login_input?.status]),
    state.projectNativeSessions.get(state.activeProjectId)?.sessions?.length,
  ]);
  if (!force && sig === state.inspectorSig) return;
  state.inspectorSig = sig;

  if (!proj) {
    body.innerHTML = `<div class="ins-empty">先打开或新建一个项目，再配置成员与流程。</div>`;
    return;
  }

  if (state.inspectorTab === 'seats') renderSeatsTab(body);
  else if (state.inspectorTab === 'flow') renderFlowTab(body, flow);
  else renderProjectTab(body, proj, projectSeats);
}

// ==================== TAB 1: MEMBERS (CLEAN ACCORDION) ====================
function renderSeatsTab(body) {
  const chat = state.chatData?.chat;
  const pid = state.activeProjectId;
  const scope = state.seatParamScope;
  const modelKey = (seatId, agentId) => JSON.stringify([chat.id, seatId, agentId, scope]);
  const openAdvanced = body.querySelector('[data-seat-card].open details[open]')?.closest('[data-seat-card]')?.dataset.seatCard;
  const participants = state.chatData?.participants || [];
  if (!chat) {
    body.innerHTML = `<div class="ins-empty">先在左侧选择或新建一个群聊。</div>`;
    return;
  }

  const headHtml = `
    <div class="ins-row">
      <span class="ins-label">群聊成员（${participants.length}）</span>
      <div style="display:flex;gap:8px;align-items:center">
        <button type="button" class="link-btn" id="btn-ins-hub">模型与账号</button>
        <button type="button" class="btn btn-primary btn-xs" id="btn-add-seat">＋ 添加</button>
      </div>
    </div>
  `;

  const rowsHtml = participants
    .map((seat) => {
      const agent = getAgentById(seat.project_agent_id || seat.agent_id) || {
        id: seat.agent_id,
        name: seat.agent_id,
        runner: seat.agent_id,
        source_kind: 'cli',
      };
      const seatKey = `${chat.id}:${seat.id}`;
      const isOpen = state.expandedSeatId === seat.id;
      const overrides = (isOpen && scope === 'project' ? seat.project_overrides : seat.overrides) || {};
      const seatCatalog = state.modelsBySeat.get(seatKey);
      const catalogError = seatCatalogErrors.get(seatKey);
      const isCatalogLoading = state.seatModelSerials.has(seatKey);
      if (isOpen && !seatCatalog && !isCatalogLoading && !catalogError) {
        void loadSeatModels(chat.id, seat.id);
      }
      const catalog = seatCatalog || state.modelsByAgent.get(agent.id) || {
        models: [],
        favorites: {},
        client_name: '',
        login_account_id: null,
      };
      const effectiveModel = overrides.model ?? seat.project_overrides?.model ?? agent.model ?? '';
      const effectiveEffort = overrides.effort ?? seat.project_overrides?.effort ?? agent.effort ?? 'auto';
      const isActive = Object.hasOwn(ACTIVE_RUN_STATUSES, seat.status);
      const isErr = ['failed', 'interrupted', 'needs_review'].includes(seat.status);

      const runs = state.chatData.runs || [];
      const recovery = chat.stage_recovery;
      const run =
        !isActive && recovery?.seat === seat.id
          ? runs.find((r) => r.id === recovery.run_id)
          : runs.findLast((r) => (r.participant_id || r.actor) === seat.id);
      const actions = runActions(run);
      const runAttrs = `data-seat="${escapeHtml(seat.id)}" data-run-id="${run?.id}"`;

      const knownIds = catalog.models.map((m) => m.id);
      const favEntries = Object.entries(catalog.favorites || {});
      const isManual = Boolean(effectiveModel) && !knownIds.includes(effectiveModel);
      const modelEntry = catalog.models.find((m) => m.id === effectiveModel);
      const allowedEfforts = modelEntry?.efforts?.length
        ? modelEntry.efforts
        : agent.source_kind === 'api' || agent.source_kind === 'custom_cli' || (isManual && agent.source_kind !== 'acp')
          ? ['auto', 'minimal', 'low', 'medium', 'high', 'max']
          : catalog.manual_efforts?.length
            ? catalog.manual_efforts
            : ['auto'];
      const draftKey = modelKey(seat.id, seat.project_agent_id || agent.id);
      const showManual = state.manualModelOpen.has(draftKey);
      const isNativeCli = agent.source_kind === 'cli' || agent.source_kind === 'local_profile';
      const permissionLabel = nativePermissionLabel(agent);
      const matchingAccounts = isNativeCli
        ? state.accounts.filter(
            (a) => a.runner === agent.runner && (a.id === (a.login_account_id || a.id) || a.id === overrides.account_id),
          )
        : [];
      const loginAccId = catalog.login_account_id || null;
      const loginAcc = loginAccId ? state.accounts.find((a) => a.id === loginAccId) : null;
      const loginStatus = loginAcc?.status || catalog.login_status || null;
      const clientLabel = seatIdentity(seat).client;
      const summaryModel = [
        clientLabel,
        modelEntry?.name || effectiveModel || '默认模型',
        effectiveEffort && effectiveEffort !== 'auto' ? EFFORT_LABELS[effectiveEffort] || effectiveEffort : '',
      ]
        .filter(Boolean)
        .join(' · ');

      const detailHtml = isOpen
        ? `<div class="seat-acc-body">
            <div class="seat-action-bar">
              <button type="button" class="btn btn-secondary btn-xs" data-direct-seat="${escapeHtml(seat.id)}">@点名</button>
              <button type="button" class="btn btn-ghost btn-xs" data-private-seat="${escapeHtml(seat.id)}">私聊</button>
              ${isActive && run ? `<button type="button" class="btn btn-danger btn-xs" data-run-action="stop" ${runAttrs}>停止</button>` : ''}
              ${
                actions.to
                  ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="skip" ${runAttrs} data-to="${escapeHtml(
                      actions.to,
                    )}">交给 @${escapeHtml(actions.to)}</button>`
                  : actions.retry
                    ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="retry" ${runAttrs}>重试</button>`
                    : ''
              }
              ${actions.skip ? `<button type="button" class="btn btn-warn btn-xs" data-run-action="skip" ${runAttrs}>跳过</button>` : ''}
              ${permissionLabel
                ? `<button type="button" class="btn btn-secondary btn-xs" data-seat-permissions="${escapeHtml(seat.id)}">${permissionLabel}</button>` : ''}
              <button type="button" class="btn btn-ghost btn-xs" data-config-agent="${escapeHtml(seat.project_agent_id || agent.id)}">配置 Agent</button>
              <button type="button" class="btn btn-ghost btn-xs" style="margin-left:auto" data-edit-seat="${escapeHtml(seat.id)}">编辑席位</button>
            </div>
            <div class="ins-row">
              <span class="card-actor-role">参数范围</span>
              <div class="segmented">
                <button type="button" class="seg-btn${scope === 'seat' ? ' active' : ''}" data-param-scope="seat">仅本群</button>
                <button type="button" class="seg-btn${scope === 'project' ? ' active' : ''}" data-param-scope="project">整个项目</button>
              </div>
            </div>

            ${
              matchingAccounts.length
                ? `<div class="field-group">
                    <div class="field-head">
                      <span>客户端 / 账号</span>
                      ${
                        overrides.account_id
                          ? `<button type="button" class="link-btn" data-seat-clear="${escapeHtml(seat.id)}:account_id">跟随 Agent 默认</button>`
                          : ''
                      }
                    </div>
                    <select class="select" data-seat-opt="${escapeHtml(seat.id)}:account_id" data-agent-id="${escapeHtml(
                      seat.project_agent_id || agent.id,
                    )}">
                      <option value="">跟随 Agent 默认账号</option>
                      ${matchingAccounts
                        .map(
                          (ac) =>
                            `<option value="${escapeHtml(ac.id)}" ${overrides.account_id === ac.id ? 'selected' : ''}>${escapeHtml(
                              ac.label || ac.id,
                            )}${ac.client_name && ac.client_name !== ac.label ? ` · ${escapeHtml(ac.client_name)}` : ''} (${escapeHtml(
                              LOGIN_LABELS[ac.status] || ac.status,
                            )})</option>`,
                        )
                        .join('')}
                    </select>
                  </div>`
                : ''
            }

            <div class="field-group">
              <div class="field-head">
                <span style="display:inline-flex;align-items:center;gap:5px">
                  <span>模型</span>
                  ${clientLabel ? `<span class="pill">${escapeHtml(clientLabel)}</span>` : ''}
                  ${isCatalogLoading ? `<span style="color:var(--text-muted)">加载中…</span>` : ''}
                </span>
                ${
                  overrides.model !== undefined
                    ? `<button type="button" class="link-btn" data-seat-clear="${escapeHtml(seat.id)}:model">恢复默认</button>`
                    : ''
                }
              </div>
              <select class="select mono" data-seat-model="${escapeHtml(seat.id)}" data-agent-id="${escapeHtml(
                seat.project_agent_id || agent.id,
              )}">
                <option value="__inherit__" ${!effectiveModel ? 'selected' : ''}>使用默认模型</option>
                ${favEntries
                  .map(
                    ([mid, alias]) =>
                      `<option value="${escapeHtml(mid)}" ${mid === effectiveModel ? 'selected' : ''}>★ ${escapeHtml(alias)} (${escapeHtml(mid)})</option>`,
                  )
                  .join('')}
                ${isManual ? `<option value="${escapeHtml(effectiveModel)}" selected>${escapeHtml(effectiveModel)} (手填)</option>` : ''}
                ${catalog.models
                  .map((m) => `<option value="${escapeHtml(m.id)}" ${m.id === effectiveModel ? 'selected' : ''}>${escapeHtml(m.name || m.id)}</option>`)
                  .join('')}
                <option value="__custom__">手填模型 ID…</option>
              </select>
              ${
                showManual
                  ? `<div style="display:flex;gap:5px;margin-top:4px">
                      <input type="text" class="input mono" data-seat-manual-in="${escapeHtml(seat.id)}" placeholder="输入模型 ID" value="${escapeHtml(
                        manualModels.get(draftKey) ?? effectiveModel,
                      )}" />
                      <button type="button" class="btn btn-primary btn-xs" data-seat-manual-ok="${escapeHtml(
                        seat.id,
                      )}" data-agent-id="${escapeHtml(seat.project_agent_id || agent.id)}">应用</button>
                    </div>`
                  : ''
              }
              <div class="seat-catalog-foot">
                ${['needs_login','quota_exhausted','blocked','account_only','session_rejected','temporarily_unavailable'].includes(loginStatus)
                  ? `<span class="pill" title="${escapeHtml(catalog.login_error || loginAcc?.detail || '')}">${escapeHtml(LOGIN_LABELS[loginStatus])}</span>` : ''}
                ${
                  catalogError
                    ? `<span class="card-actor-role" title="${escapeHtml(catalogError)}">模型目录加载失败</span>
                       <button type="button" class="link-btn" data-retry-catalog="${escapeHtml(seat.id)}">重试加载</button>`
                    : !catalog.models.length && !isCatalogLoading
                    ? `<span class="card-actor-role">${
                        catalog.source === 'pi' || agent.source_config?.adapter === 'pi'
                          ? '请先在 Pi 客户端配置模型，再刷新模型'
                          : loginAccId || catalog.can_refresh_models
                          ? `当前 ${escapeHtml(clientLabel || '客户端')} 无可用模型，请登录或刷新`
                          : '目录为空，可刷新提供方或手填模型 ID'
                      }</span>`
                    : `<span class="card-actor-role">${catalog.models.length} 个模型</span>`
                }
                <div style="display:flex;gap:5px;flex-shrink:0">
                  ${
                    loginAccId
                      ? resumeLoginButton(loginAcc) || resumeLoginButton(catalog) || `<button type="button" class="link-btn" data-seat-login-acc="${escapeHtml(loginAccId)}" data-seat-id="${escapeHtml(
                          seat.id,
                        )}" ${loginStatus === 'logging_in' ? 'disabled' : ''}>${
                          loginStatus === 'logging_in'
                            ? '等待授权…'
                            : loginStatus === 'logged_in' || loginStatus === 'configured'
                              ? `重登 ${escapeHtml(clientLabel || '')}`
                              : `登录 ${escapeHtml(clientLabel || '')}`
                        }</button>
                        <button type="button" class="link-btn" data-seat-check-acc="${escapeHtml(loginAccId)}" data-seat-id="${escapeHtml(
                          seat.id,
                        )}" ${loginStatus === 'logging_in' ? 'disabled' : ''}>刷新模型</button>`
                      : (catalog.can_refresh_models || catalog.login_input) ? localLoginControls(catalog) + localRefreshButton(catalog.agent_id, catalog) : catalog.provider_id
                        ? `<button type="button" class="link-btn" data-seat-test-prov="${escapeHtml(
                            catalog.provider_id,
                          )}" data-seat-id="${escapeHtml(seat.id)}">刷新提供方模型</button>`
                        : `<button type="button" class="link-btn" data-config-agent="${escapeHtml(seat.project_agent_id || agent.id)}">配置来源</button>`
                  }
                </div>
              </div>
            </div>

            ${
              allowedEfforts.length > 1
                ? `<div class="field-group">
                    <span class="field-head">推理档位（仅所选模型支持）</span>
                    <div class="effort-grid">
                      ${allowedEfforts
                        .map(
                          (lv) => `<button type="button" class="effort-btn${effectiveEffort === lv ? ' active' : ''}"
                            data-seat-effort="${escapeHtml(seat.id)}:${escapeHtml(lv)}"
                            data-agent-id="${escapeHtml(seat.project_agent_id || agent.id)}">${escapeHtml(EFFORT_LABELS[lv] || lv)}</button>`,
                        )
                        .join('')}
                    </div>
                  </div>`
                : ''
            }

            <details class="clean-fold" ${openAdvanced === seat.id ? 'open' : ''}>
              <summary>高级选项与原生会话</summary>
              <div class="clean-fold-body">
                <div class="form-grid-2">
                  <div class="field-group">
                    <span class="card-actor-role">温度</span>
                    <input type="number" step="0.1" min="0" max="2" class="input mono" data-seat-opt="${escapeHtml(
                      seat.id,
                    )}:temperature" data-agent-id="${escapeHtml(seat.project_agent_id || agent.id)}" value="${escapeHtml(
                      overrides.temperature ?? '',
                    )}" placeholder="默认" />
                  </div>
                </div>
                <div class="field-group">
                  <span class="card-actor-role">向用户提问权限（[[ASK_USER]]）</span>
                  <select class="select" data-seat-opt="${escapeHtml(seat.id)}:ask_user" data-agent-id="${escapeHtml(
                    seat.project_agent_id || agent.id,
                  )}">
                    <option value="" ${overrides.ask_user === undefined || overrides.ask_user === null ? 'selected' : ''}>默认继承</option>
                    <option value="true" ${overrides.ask_user === true ? 'selected' : ''}>允许主动提问</option>
                    <option value="false" ${overrides.ask_user === false ? 'selected' : ''}>禁止主动提问</option>
                  </select>
                </div>
                <div class="ins-row">
                  <span class="card-actor-role">原生配置与会话</span>
                  <div style="display:flex;gap:5px">
                    ${isNativeCli || agent.source_config?.borrow_runner
                      ? `<button type="button" class="btn btn-ghost btn-xs" data-open-native-settings="${escapeHtml(seat.id)}">原生配置</button>` : ''}
                    <button type="button" class="btn btn-secondary btn-xs" data-open-sessions="${escapeHtml(seat.id)}">管理绑定</button>
                  </div>
                </div>
              </div>
            </details>
          </div>`
        : '';

      return `
        <div class="seat-acc${isOpen ? ' open' : ''}${!seat.in_discussion ? ' muted' : ''}" data-seat-card="${escapeHtml(seat.id)}">
          <div class="seat-acc-head" data-toggle-seat="${escapeHtml(seat.id)}">
            ${actorBadgeHtml(seat.id, 'sm')}
            <div class="seat-acc-info">
              <div class="seat-acc-name">
                <span>${escapeHtml(seat.display_tag)}</span>
                ${seat.display_tag.toLowerCase() !== seat.id.toLowerCase() ? `<span class="card-actor-role">@${escapeHtml(seat.id)}</span>` : ''}
                ${isActive ? '<span class="status-dot ok pulse"></span>' : isErr ? '<span class="status-dot err"></span>' : ''}
              </div>
              <div class="seat-acc-sub mono">${escapeHtml(summaryModel)}</div>
            </div>
            <label class="seat-discuss-switch" title="是否参与讨论" data-stop-prop>
              <input type="checkbox" data-seat-discuss="${escapeHtml(seat.id)}" ${seat.in_discussion ? 'checked' : ''} />
              <span>参议</span>
            </label>
            <span class="seat-acc-chev" aria-hidden="true">${isOpen ? '▴' : '▾'}</span>
          </div>
          ${detailHtml}
        </div>
      `;
    })
    .join('');

  const joined = new Set(participants.map(p => p.project_agent_id || p.agent_id));
  const available = state.agents.filter((a) => !joined.has(a.id));
  const availableHtml = available.length ? `<div class="ins-label">可加入本群</div>
    <div class="seat-acc-list">${available.map((a) => `<div class="seat-acc"><div class="seat-acc-head">
      <span class="seat-acc-info">${escapeHtml(agentLabel(a))}</span>
      <button type="button" class="btn btn-ghost btn-xs" data-config-agent="${escapeHtml(a.id)}">配置 Agent</button>
      <button type="button" class="btn btn-secondary btn-xs" data-join-agent="${escapeHtml(a.id)}">加入本群</button>
    </div></div>`).join('')}</div>` : '';
  body.innerHTML = `${headHtml}<div class="seat-acc-list">${rowsHtml}</div>${availableHtml}`;
  bindLocalControls(body);
  body.querySelectorAll('[data-retry-catalog]').forEach((btn) => {
    btn.onclick = () => {
      btn.disabled = true;
      void loadSeatModels(chat.id, btn.dataset.retryCatalog, { force: true, discover: true });
    };
  });

  body.querySelectorAll('[data-config-agent]').forEach((b) => {
    b.onclick = () => hooks.onEditAgent(b.dataset.configAgent);
  });
  body.querySelectorAll('[data-join-agent]').forEach((b) => {
    b.onclick = () => openSeatModal(null, getAgentById(b.dataset.joinAgent));
  });

  body.querySelector('#btn-add-seat').onclick = () => openSeatModal(null);
  body.querySelector('#btn-ins-hub').onclick = () => {
    setDrawers({});
    hooks.onOpenHub('accounts');
  };
  body.querySelectorAll('[data-stop-prop]').forEach((el) => {
    el.onclick = (e) => e.stopPropagation();
  });
  body.querySelectorAll('[data-toggle-seat]').forEach((row) => {
    row.onclick = () => {
      const id = row.dataset.toggleSeat;
      state.expandedSeatId = state.expandedSeatId === id ? null : id;
      if (state.expandedSeatId && state.activeChatId) {
        void loadSeatModels(state.activeChatId, state.expandedSeatId, { discover: true });
      }
      renderInspector(true);
    };
  });
  body.querySelectorAll('[data-param-scope]').forEach((b) => {
    b.onclick = () => {
      state.seatParamScope = b.dataset.paramScope;
      renderInspector(true);
    };
  });
  body.querySelectorAll('[data-direct-seat]').forEach((b) => {
    b.onclick = () => {
      setDrawers({});
      hooks.onTargetSeat(b.dataset.directSeat);
    };
  });
  body.querySelectorAll('[data-private-seat]').forEach((b) => {
    b.onclick = () => {
      setDrawers({});
      void openPrivateDrawer(b.dataset.privateSeat);
    };
  });
  body.querySelectorAll('[data-edit-seat]').forEach((b) => {
    b.onclick = () => openSeatModal(getParticipantById(b.dataset.editSeat));
  });
  body.querySelectorAll('[data-seat-discuss]').forEach((chk) => {
    chk.onchange = async () => {
      try {
        await api.patchParticipant(chat.id, chk.dataset.seatDiscuss, { in_discussion: chk.checked });
        if (state.activeChatId !== chat.id) return;
        await hooks.onRefreshChat();
        toast(chk.checked ? '已加入讨论' : '已设为仅旁听（仍可 @点名）');
      } catch (err) {
        toast(err.message);
        renderInspector(true);
      }
    };
  });
  body.querySelectorAll('[data-run-action]').forEach((btn) => {
    btn.onclick = () => void hooks.onRunAction(btn);
  });

  const patchSeatOption = async (seatId, agentId, patch, { reloadCatalog = false } = {}) => {
    const cid = chat.id;
    if (state.activeChatId !== cid) return;
    const key = modelKey(seatId, agentId);
    const draft = manualModels.get(key);
    try {
      if (scope === 'project') {
        await api.patchProjectAgent(pid, agentId, patch);
      } else {
        await api.patchParticipant(cid, seatId, { overrides: patch });
      }
      if (Object.hasOwn(patch, 'model') && draft === manualModels.get(key)) {
        state.manualModelOpen.delete(key);
        manualModels.delete(key);
      }
      if (state.activeChatId !== cid) return;
      if (reloadCatalog) {
        await Promise.all([hooks.onRefreshChat(), loadSeatModels(cid, seatId, { force: true })]);
      } else {
        await hooks.onRefreshChat();
      }
      if (cid !== state.activeChatId) return;
      renderInspector(true);
      toast('已保存（下一轮生效）');
    } catch (err) {
      toast(err.message);
      renderInspector(true);
    }
  };

  body.querySelectorAll('[data-seat-model]').forEach((sel) => {
    sel.onchange = async () => {
      const seatId = sel.dataset.seatModel;
      const agentId = sel.dataset.agentId;
      if (sel.value === '__custom__') {
        state.manualModelOpen.add(modelKey(seatId, agentId));
        renderInspector(true);
        body.querySelector(`[data-seat-manual-in="${seatId}"]`)?.focus();
        return;
      }
      const nextModel = sel.value === '__inherit__' ? null : sel.value;
      const patch = { model: nextModel };
      const seat = getParticipantById(seatId);
      const cat = state.modelsBySeat.get(`${state.activeChatId}:${seatId}`) || state.modelsByAgent.get(agentId);
      if (nextModel && cat) {
        const found = cat.models.find((m) => m.id === nextModel);
        const curEff = (scope === 'project' ? null : seat?.overrides?.effort) ??
          seat?.project_overrides?.effort ?? getAgentById(agentId)?.effort ?? 'auto';
        if (found && !found.efforts.includes(curEff)) patch.effort = 'auto';
      }
      await patchSeatOption(seatId, agentId, patch);
    };
  });
  body.querySelectorAll('[data-seat-manual-ok]').forEach((btn) => {
    const input = body.querySelector(`[data-seat-manual-in="${btn.dataset.seatManualOk}"]`);
    input.oninput = () => manualModels.set(modelKey(btn.dataset.seatManualOk, btn.dataset.agentId), input.value);
    btn.onclick = async () => {
      const seatId = btn.dataset.seatManualOk;
      const val = input.value.trim();
      if (!val) return;
      await patchSeatOption(seatId, btn.dataset.agentId, { model: val, effort: 'auto' });
    };
  });
  body.querySelectorAll('[data-seat-effort]:not([disabled])').forEach((btn) => {
    btn.onclick = async () => {
      const [seatId, lvl] = btn.dataset.seatEffort.split(':');
      await patchSeatOption(seatId, btn.dataset.agentId, { effort: lvl });
    };
  });
  body.querySelectorAll('[data-seat-clear]').forEach((btn) => {
    btn.onclick = async () => {
      const [seatId, field] = btn.dataset.seatClear.split(':');
      const seat = getParticipantById(seatId);
      await patchSeatOption(seatId, seat?.project_agent_id || seat?.agent_id || seatId, { [field]: null }, { reloadCatalog: field === 'account_id' || field === 'provider_id' });
    };
  });
  body.querySelectorAll('[data-seat-opt]').forEach((el) => {
    el.onchange = async () => {
      const [seatId, field] = el.dataset.seatOpt.split(':');
      let val = el.value.trim();
      if (!val) val = null;
      else if (field === 'temperature') val = parseFloat(val);
      else if (field === 'ask_user') val = val === 'true';
      const reloadCatalog = field === 'account_id' || field === 'provider_id';
      await patchSeatOption(seatId, el.dataset.agentId, { [field]: val }, { reloadCatalog });
    };
  });
  const reloadSeatCatalog = async (seatId) => {
    if (state.activeChatId === chat.id) await loadSeatModels(chat.id, seatId, { force: true });
  };
  body.querySelectorAll('[data-seat-login-acc]').forEach((btn) => {
    btn.onclick = async () => {
      const accId = btn.dataset.seatLoginAcc;
      const seatId = btn.dataset.seatId;
      btn.disabled = true;
      try {
        const result = await api.accountLogin(accId);
        openNativeLoginDialog(result.login_input);
        await hooks.onRefreshSources();
        await reloadSeatCatalog(seatId);
        toast('已发起客户端登录，授权完成后将自动刷新模型目录');
      } catch (err) {
        await hooks.onRefreshSources().catch(() => {});
        await reloadSeatCatalog(seatId);
        toast(err.message);
      }
    };
  });
  body.querySelectorAll('[data-seat-check-acc]').forEach((btn) => {
    btn.onclick = async () => {
      const accId = btn.dataset.seatCheckAcc;
      const seatId = btn.dataset.seatId;
      btn.disabled = true;
      btn.textContent = '刷新中…';
      try {
        await api.accountCheck(accId);
        await hooks.onRefreshSources();
        await reloadSeatCatalog(seatId);
        toast('已刷新账号状态与席位模型目录');
      } catch (err) {
        await hooks.onRefreshSources().catch(() => {});
        await reloadSeatCatalog(seatId);
        toast(err.message);
      }
    };
  });
  body.querySelectorAll('[data-seat-test-prov]').forEach((btn) => {
    btn.onclick = async () => {
      const pid = btn.dataset.seatTestProv;
      const seatId = btn.dataset.seatId;
      btn.disabled = true;
      btn.textContent = '刷新中…';
      try {
        await api.testProvider(pid);
        await hooks.onRefreshSources();
        await reloadSeatCatalog(seatId);
        toast('已刷新提供方模型目录');
      } catch (err) {
        renderInspector(true);
        toast(err.message);
      }
    };
  });
  body.querySelectorAll('[data-open-native-settings]').forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const res = await api.openNativeSettings(state.activeChatId, btn.dataset.openNativeSettings);
        toast(res?.path ? `已打开原生配置：${res.path}` : '已在编辑器打开原生配置文件');
      } catch (err) {
        toast('打开原生配置失败：' + err.message);
      } finally {
        btn.disabled = false;
      }
    };
  });
  body.querySelectorAll('[data-open-sessions]').forEach((btn) => {
    btn.onclick = () => void openSeatSessionsModal(btn.dataset.openSessions);
  });
}

// ==================== TAB 2: WORKFLOW ====================
function flowSummaryHtml(flow, participants) {
  if (!flow || flow.loading) return '<div class="card-actor-role">正在读取本群流程…</div>';
  const seats = participants.map(p => p.id);
  const title = flow.steps.length ? flow.name : '尚未设置本群默认工作流';
  const version = flow.dirty ? '当前修改 · 未设为默认' : flow.revision ? `本群默认 · v${flow.revision}` : '本群流程';
  return `<section class="card flow-summary">
    <div class="ins-row"><span class="ins-label">${version}</span>
      <button type="button" class="link-btn" data-edit-flow="">打开画布 ↗</button>
    </div>
    <strong>${escapeHtml(title)}</strong>
    ${flow.liveId ? `<div class="kv-box">本次运行 #${flow.liveId} · ${escapeHtml(flow.liveName || '工作流')}
      ${flow.liveReviewers?.length ? `<div>${escapeHtml(flow.liveReviewers.join('、'))}</div>` : ''}
      <div class="card-actor-role">下方编辑本群流程，保存后不会立即切换本次运行。</div></div>` : ''}
    ${flow.conflict ? `<div class="inline-err">${escapeHtml(flow.conflict)}</div>` : ''}
    ${!flow.steps.length ? '<div class="card-actor-role">打开画布，从模板开始或自己搭建流程。</div>' : `
      <div class="card-actor-role">多条去向默认由本块第一席选线。也可固定给一位群成员。点块名调整执行席位和顺序。</div>
      ${flow.steps.map(step => {
        const id = escapeHtml(step.id);
        const name = escapeHtml(step.name);
        const reviewer = step.policy === 'reviewer';
        const legacy = step.policy === 'auto';
        const summary = reviewer || legacy ? (step.routes > 1 ? '选线人' : '自动交接')
          : step.label + (step.route_agent ? ' · @' + step.route_agent : '');
        return `<div class="flow-step" data-flow-step="${id}">
          <div class="ins-row"><button type="button" class="link-btn" data-edit-flow="${id}" title="在画布编辑此块">${name}</button>
            <span class="card-actor-role">${escapeHtml(summary)}</span></div>
          ${step.agents?.length ? `<div class="card-actor-role">执行 · ${step.agents.map(s => '@' + escapeHtml(s)).join('、')}</div>` : ''}
          ${(reviewer || legacy) && step.routes > 1 ? `<select class="select" data-flow-reviewer="${id}" aria-label="${name}选线人">
            ${legacy ? `<option selected disabled>${step.agents.length === 1 ? '由执行席 @' + escapeHtml(step.agents[0]) + ' 直接选线' : escapeHtml(step.label)}</option>` : ''}
            ${routeSeatOptions(step, seats)}</select>` : ''}
        </div>`;
      }).join('')}
      ${flow.dirty ? `<button class="btn btn-primary btn-full" type="button" id="fl-save-workflow" ${flow.conflict ? 'disabled' : ''}>将当前画布设为本群默认</button>` : ''}
    `}
  </section>`;
}

function renderFlowTab(body, flow) {
  const chat = state.chatData?.chat;
  const participants = state.chatData?.participants || [];
  const cid = state.activeChatId;
  const saved = state.discussion;
  if (!chat || !saved) {
    body.innerHTML = `<div class="ins-empty">先选择或新建一个群聊。</div>`;
    return;
  }

  // 只覆盖本群编辑过的字段，保留其他入口刚更新的成员、分工和 Skill。
  const draft = flowDrafts.get(cid);
  const cfg = { ...saved, ...draft?.fields, assignments: { ...saved.assignments, ...draft?.assignments } };
  const order = (cfg.order || []).filter((id) => participants.some((p) => p.id === id));
  const notInOrder = participants.filter((p) => !order.includes(p.id)).map((p) => p.id);
  const allOrdered = [...order, ...notInOrder];
  const seatOptions = (selected) =>
    participants
      .map(
        (p) =>
          `<option value="${escapeHtml(p.id)}" ${p.id === selected ? 'selected' : ''}>${escapeHtml(seatIdentity(p).title)}</option>`,
      )
      .join('');

  const steps = Array.isArray(cfg.steps) ? cfg.steps.map((s) => ({ ...s })) : [];
  const writers = new Set(cfg.writers || []);
  const activePreset =
    cfg.execution === 'worktree'
      ? 'worktree'
      : cfg.mode === 'parallel' && cfg.manual_approval
        ? 'parallel_gate'
        : cfg.mode === 'sequential' && !cfg.manual_approval
          ? 'classic'
          : '';

  const basic = flow && !flow.loading && !flow.steps.length && !flow.liveId && !flow.conflict;
  body.innerHTML = `
    ${flowSummaryHtml(flow, participants)}
    <form id="flow-form" class="flow-clean-form">
      <div class="ins-row">
        <span class="ins-label">本群协作设置</span>
        <button type="button" id="fl-reset" class="link-btn" ${draft ? '' : 'hidden'}>撤销未保存修改</button>
      </div>
      ${basic ? `<details class="clean-fold" id="fl-basic">
      <summary>基础模式设置（未使用工作流时）</summary>
      <div class="clean-fold-body">
    <div class="field-group">
      <div class="ins-row">
        <span class="ins-label">快速选择协作模式</span>
      </div>
      <div class="preset-stack">
        <button type="button" class="preset-card${activePreset === 'parallel_gate' ? ' active' : ''}" data-preset="parallel_gate">
          <strong>并行讨论 · 人工拍板</strong>
          <span>成员独立给方案并互评，等你确认后再写代码</span>
        </button>
        <button type="button" class="preset-card${activePreset === 'classic' ? ' active' : ''}" data-preset="classic">
          <strong>顺序接力 · 自动推进</strong>
          <span>按顺序接力收敛，自动流转到后端、审查与前端</span>
        </button>
        <button type="button" class="preset-card${activePreset === 'worktree' ? ' active' : ''}" data-preset="worktree">
          <strong>并行 Worktree 开发</strong>
          <span>各席位从本地快照并行开发，合并后写回项目</span>
        </button>
      </div>
    </div>

      <div class="card">
        <div class="form-grid-2">
          <div class="field-group">
            <span class="card-actor-role">讨论方式</span>
            <select id="fl-mode" class="select">
              <option value="parallel" ${cfg.mode === 'parallel' ? 'selected' : ''}>并行发散</option>
              <option value="sequential" ${cfg.mode === 'sequential' ? 'selected' : ''}>顺序接力</option>
              <option value="judge" ${cfg.mode === 'judge' ? 'selected' : ''}>辩论裁判</option>
            </select>
          </div>
          ${roundLimitField('fl-rounds', cfg.max_rounds, 10)}
        </div>
        <label class="clean-check">
          <input id="fl-manual" type="checkbox" ${cfg.manual_approval ? 'checked' : ''} />
          <span>方案产出后先停下，由我拍板确认</span>
        </label>
      </div>
      <div class="card">
        <div class="field-group">
          <span class="card-actor-role">代码执行方式</span>
          <select id="fl-exec" class="select">
            <option value="serial" ${cfg.execution === 'serial' ? 'selected' : ''}>串行分工（后端 → 审查 → 前端）</option>
            <option value="single" ${cfg.execution === 'single' ? 'selected' : ''}>单席位直接写入</option>
            <option value="worktree" ${cfg.execution === 'worktree' ? 'selected' : ''}>多席位并行 Worktree</option>
          </select>
        </div>
        <div class="form-grid-3">
          <div class="field-group"><span class="card-actor-role">后端</span><select id="fl-be" class="select">${seatOptions(cfg.assignments?.backend)}</select></div>
          <div class="field-group"><span class="card-actor-role">审查</span><select id="fl-rev" class="select">${seatOptions(cfg.assignments?.review)}</select></div>
          <div class="field-group"><span class="card-actor-role">前端</span><select id="fl-fe" class="select">${seatOptions(cfg.assignments?.frontend)}</select></div>
        </div>
      </div>

      <details class="clean-fold">
        <summary>高级编排（顺序 / 策略 / 自定义阶段）</summary>
        <div class="clean-fold-body">
          <div class="form-grid-2">
            <div class="field-group">
              <span class="card-actor-role">收敛策略</span>
              <select id="fl-consensus" class="select">
                <option value="all_agree" ${cfg.consensus_policy === 'all_agree' ? 'selected' : ''}>全员同意</option>
                <option value="no_block" ${cfg.consensus_policy === 'no_block' ? 'selected' : ''}>无人反对</option>
                <option value="synthesizer_decides" ${cfg.consensus_policy === 'synthesizer_decides' ? 'selected' : ''}>汇总裁定</option>
              </select>
            </div>
            <div class="field-group">
              <span class="card-actor-role">汇总席位</span>
              <select id="fl-synth" class="select">${seatOptions(cfg.assignments?.synthesis)}</select>
            </div>
          </div>

          <div class="field-group">
            <span class="card-actor-role">讨论轮超时（秒，留空不限时）</span>
            <input id="fl-round-timeout" class="input mono" type="number" min="1" max="3600" placeholder="1–3600，留空不限" value="${escapeHtml(
              cfg.round_timeout_sec ?? '',
            )}" />
          </div>

          <label class="clean-check">
            <input id="fl-auto-scope" type="checkbox" ${cfg.auto_scope ? 'checked' : ''} />
            <span>免拍板时，由审查席位自动判定开发范围</span>
          </label>

          <div class="field-group">
            <span class="card-actor-role">发言顺序</span>
            <div id="fl-order-list" style="display:flex;flex-direction:column;gap:4px"></div>
          </div>

          <div id="fl-serial-box" style="display:flex;flex-direction:column;gap:6px" ${cfg.execution !== 'serial' ? 'hidden' : ''}>
            <div class="ins-row">
              <span class="card-actor-role">自定义阶段 (<span id="fl-step-count">${steps.length}</span>)</span>
              <button type="button" class="link-btn" id="fl-add-step">＋ 添加阶段</button>
            </div>
            <div id="fl-steps-list" style="display:flex;flex-direction:column;gap:6px"></div>
          </div>

          <div id="fl-writers-box" style="display:flex;flex-direction:column;gap:5px" ${cfg.execution === 'serial' ? 'hidden' : ''}>
            <span class="card-actor-role">并行 / 单席位写入成员</span>
            ${participants
              .map(
                (p) => `<label class="order-row" style="cursor:pointer">
                  <span>${escapeHtml(seatIdentity(p).title)}</span>
                  <input type="checkbox" class="fl-writer-chk" value="${escapeHtml(p.id)}" ${writers.has(p.id) ? 'checked' : ''} />
                </label>`,
              )
              .join('')}
          </div>
        </div>
      </details>

      </div>
      </details>` : ''}
      <div class="card">
        <label class="clean-check" title="开启后，对持续分歧或缺失的关键偏好显示提问卡（即时保存）">
          <input id="fl-allow-questions" type="checkbox" ${cfg.allow_discussion_questions ? 'checked' : ''} />
          <span>允许讨论席位主动向我提问（即时生效）</span>
        </label>
        <div class="ins-row">
          <label class="clean-check" style="margin:0">
            <input id="fl-auto-takeover" type="checkbox" ${cfg.auto_takeover ? 'checked' : ''} />
            <span>失败自动候补接替（限流/额度/服务不可用）</span>
          </label>
        </div>
        <details class="clean-fold" ${cfg.auto_takeover ? 'open' : ''}>
          <summary>候补席位顺序映射</summary>
          <div class="clean-fold-body" id="fl-fallback-box"></div>
        </details>
      </div>

      <div class="card">
        <div class="ins-row">
          <span class="ins-label">Skill 注入（${(cfg.skill_injections || []).length}）</span>
          <button type="button" class="link-btn" id="fl-open-skills">配置 Skill</button>
        </div>
        ${
          (cfg.skill_injections || []).length
            ? `<div style="display:flex;flex-direction:column;gap:4px">
                ${(cfg.skill_injections || [])
                  .slice(0, 4)
                  .map(
                    (r) => `<div class="kv-box" style="font-size:11px">
                      <div class="mono" style="color:var(--text)">${escapeHtml(r.skill_id)}</div>
                      <div style="color:var(--text-muted)">${escapeHtml(
                        (r.seats?.length ? r.seats.map((s) => '@' + s).join('、') : '全部席位') +
                          ' · ' +
                          (r.stages?.length ? r.stages.map((k) => state.skillsCatalog?.stages?.[k] || ROLES[k] || k).join('、') : '全部阶段'),
                      )}</div>
                    </div>`,
                  )
                  .join('')}
                ${
                  (cfg.skill_injections || []).length > 4
                    ? `<div class="card-actor-role">另有 ${(cfg.skill_injections || []).length - 4} 条规则，点击「配置 Skill」查看全部</div>`
                    : ''
                }
              </div>`
            : `<div class="card-actor-role">未配置注入规则；支持一次多选并限定席位或阶段。</div>`
        }
      </div>

      <button type="submit" class="btn btn-secondary btn-full" id="fl-save">保存本群协作设置</button>
      ${basic ? '<button type="submit" class="btn btn-secondary btn-full" id="fl-default">保存并设为新群默认</button>' : ''}
    </form>
  `;

  body.querySelectorAll('[data-edit-flow]').forEach(btn => {
    btn.onclick = () => hooks.onEditWorkflow(btn.dataset.editFlow);
  });
  body.querySelectorAll('[data-flow-reviewer]').forEach(select => {
    select.onchange = () => {
      if (state.activeChatId !== cid) return;
      setWorkflowReviewer(select.dataset.flowReviewer, select.value, flow.editSerial);
      renderInspector(true);
    };
  });
  body.querySelector('#fl-save-workflow')?.addEventListener('click', async e => {
    if (state.activeChatId !== cid) return;
    e.currentTarget.disabled = true;
    await saveWorkflowDefault();
    if (state.activeChatId === cid) renderInspector(true);
  });

  const orderState = allOrdered.map((id) => ({ id, enabled: order.includes(id) }));
  const renderOrderList = () => {
    const box = body.querySelector('#fl-order-list');
    box.innerHTML = orderState
      .map((item, idx) => {
        const p = getParticipantById(item.id);
        return `<div class="order-row">
          <label style="display:flex;align-items:center;gap:6px;cursor:pointer;min-width:0">
            <input type="checkbox" data-ord-chk="${idx}" ${item.enabled ? 'checked' : ''} />
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(p ? seatIdentity(p).title : item.id)}</span>
          </label>
          <div style="display:flex;gap:2px">
            <button type="button" class="btn btn-ghost btn-xs" data-ord-up="${idx}" ${idx === 0 ? 'disabled' : ''}>↑</button>
            <button type="button" class="btn btn-ghost btn-xs" data-ord-dn="${idx}" ${idx === orderState.length - 1 ? 'disabled' : ''}>↓</button>
          </div>
        </div>`;
      })
      .join('');
    box.querySelectorAll('[data-ord-chk]').forEach((c) => {
      c.onchange = () => (orderState[Number(c.dataset.ordChk)].enabled = c.checked);
    });
    box.querySelectorAll('[data-ord-up]').forEach((b) => {
      b.onclick = () => {
        const i = Number(b.dataset.ordUp);
        [orderState[i - 1], orderState[i]] = [orderState[i], orderState[i - 1]];
        renderOrderList();
        remember();
      };
    });
    box.querySelectorAll('[data-ord-dn]').forEach((b) => {
      b.onclick = () => {
        const i = Number(b.dataset.ordDn);
        [orderState[i + 1], orderState[i]] = [orderState[i], orderState[i + 1]];
        renderOrderList();
        remember();
      };
    });
  };
  if (basic) renderOrderList();

  const renderStepsList = () => {
    const box = body.querySelector('#fl-steps-list');
    body.querySelector('#fl-step-count').textContent = steps.length;
    const add = body.querySelector('#fl-add-step');
    add.disabled = steps.length >= 40;
    add.textContent = add.disabled ? '已达 40 个阶段' : '＋ 添加阶段';
    if (!steps.length) {
      box.innerHTML = `<div class="card-actor-role">留空则按默认串行分工执行。</div>`;
      return;
    }
    box.innerHTML = steps
      .map(
        (st, idx) => `<div class="step-card">
          <div class="form-grid-2">
            <select class="select" data-st-role="${idx}">
              ${['backend', 'review', 'frontend', 'single']
                .map((r) => `<option value="${r}" ${st.role === r ? 'selected' : ''}>${ROLES[r] || r}</option>`)
                .join('')}
            </select>
            <select class="select" data-st-seat="${idx}">${seatOptions(st.seat)}</select>
          </div>
          <input type="text" class="input" maxlength="4000" data-st-inst="${idx}" placeholder="阶段说明（可选）" value="${escapeHtml(st.instruction || '')}" />
          <div class="ins-row">
            <span class="card-actor-role">阶段 #${idx + 1}</span>
            <button type="button" class="link-btn" style="color:var(--err)" data-st-del="${idx}">移除</button>
          </div>
        </div>`,
      )
      .join('');
    box.querySelectorAll('[data-st-role]').forEach((s) => (s.onchange = () => (steps[Number(s.dataset.stRole)].role = s.value)));
    box.querySelectorAll('[data-st-seat]').forEach((s) => (s.onchange = () => (steps[Number(s.dataset.stSeat)].seat = s.value)));
    box.querySelectorAll('[data-st-inst]').forEach((s) => (s.oninput = () => (steps[Number(s.dataset.stInst)].instruction = s.value)));
    box.querySelectorAll('[data-st-del]').forEach((b) => {
      b.onclick = () => {
        steps.splice(Number(b.dataset.stDel), 1);
        renderStepsList();
        remember();
      };
    });
  };
  if (basic) renderStepsList();

  const fallbackStages = Object.keys(FALLBACK_STAGE_LABELS);
  const fallbackState = {};
  for (const stage of fallbackStages) {
    const raw = cfg.fallback_seats?.[stage];
    fallbackState[stage] = Array.isArray(raw) ? raw.filter((s) => participants.some((p) => p.id === s)) : [];
  }
  const renderFallbackEditor = () => {
    const box = body.querySelector('#fl-fallback-box');
    if (!box) return;
    box.innerHTML = fallbackStages
      .map((stage) => {
        const list = fallbackState[stage] || [];
        const remaining = participants.filter((p) => !list.includes(p.id));
        return `<div class="fallback-stage-row">
          <div class="ins-row">
            <span class="card-actor-role">${escapeHtml(FALLBACK_STAGE_LABELS[stage])}</span>
            ${
              remaining.length
                ? `<select class="select fallback-add-sel" data-fb-add="${stage}" style="width:auto;min-width:110px">
                    <option value="">＋ 添加候补</option>
                    ${remaining.map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(seatIdentity(p).title)}</option>`).join('')}
                  </select>`
                : ''
            }
          </div>
          <div class="fallback-chips">
            ${
              list.length
                ? list
                    .map(
                      (sid, i) => `<span class="att-chip">
                        <span>${i + 1}. @${escapeHtml(sid)}</span>
                        ${i > 0 ? `<button type="button" class="att-chip-del" data-fb-up="${stage}:${i}" title="前移">←</button>` : ''}
                        ${i < list.length - 1 ? `<button type="button" class="att-chip-del" data-fb-dn="${stage}:${i}" title="后移">→</button>` : ''}
                        <button type="button" class="att-chip-del" data-fb-del="${stage}:${i}" title="移除">✕</button>
                      </span>`,
                    )
                    .join('')
                : `<span class="card-actor-role" style="font-size:11px">未设置候补</span>`
            }
          </div>
        </div>`;
      })
      .join('');
    box.querySelectorAll('[data-fb-add]').forEach((sel) => {
      sel.onchange = () => {
        const stage = sel.dataset.fbAdd;
        if (sel.value && !fallbackState[stage].includes(sel.value)) {
          fallbackState[stage].push(sel.value);
          renderFallbackEditor();
          remember();
        }
      };
    });
    box.querySelectorAll('[data-fb-up]').forEach((b) => {
      b.onclick = () => {
        const [stage, idxStr] = b.dataset.fbUp.split(':');
        const i = Number(idxStr);
        [fallbackState[stage][i - 1], fallbackState[stage][i]] = [fallbackState[stage][i], fallbackState[stage][i - 1]];
        renderFallbackEditor();
        remember();
      };
    });
    box.querySelectorAll('[data-fb-dn]').forEach((b) => {
      b.onclick = () => {
        const [stage, idxStr] = b.dataset.fbDn.split(':');
        const i = Number(idxStr);
        [fallbackState[stage][i + 1], fallbackState[stage][i]] = [fallbackState[stage][i], fallbackState[stage][i + 1]];
        renderFallbackEditor();
        remember();
      };
    });
    box.querySelectorAll('[data-fb-del]').forEach((b) => {
      b.onclick = () => {
        const [stage, idxStr] = b.dataset.fbDel.split(':');
        fallbackState[stage].splice(Number(idxStr), 1);
        renderFallbackEditor();
        remember();
      };
    });
  };
  renderFallbackEditor();

  // Instant toggle for allow_discussion_questions — submits ONLY that boolean field per spec.
  const allowQChk = body.querySelector('#fl-allow-questions');
  allowQChk?.addEventListener('change', async () => {
    allowQChk.disabled = true;
    try {
      await api.patchDiscussion(cid, { allow_discussion_questions: allowQChk.checked });
      if (state.activeChatId !== cid) return;
      await hooks.onRefreshChat();
      if (state.activeChatId !== cid) return;
      renderInspector();
      toast(allowQChk.checked ? '已开启讨论席位主动提问' : '已关闭讨论提问，未答问题将转入待拍板项');
    } catch (err) {
      allowQChk.checked = !allowQChk.checked;
      toast(err.message);
    } finally {
      allowQChk.disabled = false;
    }
  });

  body.querySelector('#fl-open-skills')?.addEventListener('click', () => hooks.onOpenSkills());

  const execSel = body.querySelector('#fl-exec');
  if (basic) {
    body.querySelector('#fl-add-step').onclick = () => {
      if (!participants.length) return toast('请先添加群聊成员');
      steps.push({ role: 'backend', seat: participants[0].id, instruction: '' });
      renderStepsList();
      remember();
    };

    const updatePresetHighlight = () => {
      const mode = body.querySelector('#fl-mode').value;
      const manual = body.querySelector('#fl-manual').checked;
      const selected = execSel.value === 'worktree' ? 'worktree'
        : mode === 'parallel' && manual ? 'parallel_gate'
          : mode === 'sequential' && !manual ? 'classic' : '';
      body.querySelectorAll('[data-preset]').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.preset === selected);
      });
    };
    execSel.onchange = () => {
      body.querySelector('#fl-serial-box').hidden = execSel.value !== 'serial';
      body.querySelector('#fl-writers-box').hidden = execSel.value === 'serial';
      updatePresetHighlight();
    };
    body.querySelector('#fl-mode').addEventListener('change', updatePresetHighlight);
    body.querySelector('#fl-manual').addEventListener('change', updatePresetHighlight);

    body.querySelectorAll('[data-preset]').forEach((btn) => {
      btn.onclick = () => {
        const preset = btn.dataset.preset;
        body.querySelector('#fl-mode').value = preset === 'classic' ? 'sequential' : 'parallel';
        body.querySelector('#fl-manual').checked = preset !== 'classic';
        execSel.value = preset === 'worktree' ? 'worktree' : 'serial';
        execSel.onchange();
        remember();
        toast('模式已切换，保存后生效');
      };
    });
  }
  const readRoundLimit = basic && bindRoundLimit(body, 'fl-rounds');
  const form = body.querySelector('#flow-form');
  const readFields = () => {
    const common = {
      auto_takeover: Boolean(body.querySelector('#fl-auto-takeover')?.checked),
      fallback_seats: Object.fromEntries(fallbackStages.map((s) => [s, [...(fallbackState[s] || [])]])),
    };
    if (!basic) return common;
    const rtRaw = body.querySelector('#fl-round-timeout').value;
    return {
      mode: body.querySelector('#fl-mode').value,
      max_rounds: readRoundLimit(),
      round_timeout_sec: rtRaw ? Number(rtRaw) : null,
      consensus_policy: body.querySelector('#fl-consensus').value,
      manual_approval: body.querySelector('#fl-manual').checked,
      auto_scope: body.querySelector('#fl-auto-scope').checked,
      ...common,
      order: orderState.filter((x) => x.enabled).map((x) => x.id),
      assignments: {
        synthesis: body.querySelector('#fl-synth').value,
        backend: body.querySelector('#fl-be').value,
        review: body.querySelector('#fl-rev').value,
        frontend: body.querySelector('#fl-fe').value,
      },
      execution: execSel.value,
      writers: [...body.querySelectorAll('.fl-writer-chk:checked')].map((c) => c.value),
      steps: steps.map((s) => ({...s})),
    };
  };
  const reset = body.querySelector('#fl-reset');
  const folds = [...form.querySelectorAll('details')];
  if (draft) folds.forEach((fold, i) => { fold.open = draft.open[i]; });
  const baseline = {...saved, fallback_seats: Object.fromEntries(fallbackStages.map((s) => [s, saved.fallback_seats?.[s] || []]))};
  function remember(event) {
    if (event?.target === allowQChk || cid !== state.activeChatId) return;
    const {assignments = {}, ...fields} = readFields();
    for (const role of Object.keys(assignments)) {
      if (assignments[role] === saved.assignments?.[role]) delete assignments[role];
    }
    for (const field of Object.keys(fields)) {
      if (JSON.stringify(fields[field]) === JSON.stringify(baseline[field])) delete fields[field];
    }
    reset.hidden = !Object.keys(fields).length && !Object.keys(assignments).length;
    if (reset.hidden) flowDrafts.delete(cid);
    else flowDrafts.set(cid, {fields, assignments, open: folds.map((fold) => fold.open)});
  }
  form.addEventListener('input', remember);
  form.addEventListener('change', remember);
  reset.onclick = () => {
    flowDrafts.delete(cid);
    renderInspector(true);
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (state.activeChatId !== cid) return;
    const asDefault = e.submitter?.id === 'fl-default';
    const saveBtn = body.querySelector('#fl-save');
    const defaultBtn = body.querySelector('#fl-default');
    const patch = readFields();
    if (basic && !patch.order.length) {
      toast('请至少保留一位参议成员');
      return;
    }
    if (basic && patch.execution !== 'serial' && steps.length) {
      toast('已保留自定义串行阶段；请切回串行，或先删除这些阶段再保存其他执行方式');
      return;
    }
    const submitted = flowDrafts.get(cid);
    if (defaultBtn) defaultBtn.disabled = true;
    saveBtn.disabled = true;
    let flowSaved = false;
    try {
      await api.patchDiscussion(cid, patch);
      if (submitted === flowDrafts.get(cid)) flowDrafts.delete(cid);
      flowSaved = true;
      if (asDefault) await api.saveChatDefaults(cid);
      if (cid === state.activeChatId) {
        await hooks.onRefreshChat();
        renderInspector(true);
      }
      toast(asDefault ? '已设为所有项目的新群默认配置' : '流程设置已保存');
    } catch (err) {
      if (asDefault && flowSaved && err.status === 404) {
        toast('当前群已保存。重启工作台后可设为新群默认。');
      } else {
        toast(asDefault && flowSaved ? '当前群已保存。' + err.message : err.message);
      }
    } finally {
      if (defaultBtn) defaultBtn.disabled = false;
      saveBtn.disabled = false;
    }
  };
}

const flowDrafts = new Map();

// ==================== TAB 3: PROJECT STATUS + COLLAPSED RUN LOG ====================
const checkingQuotas = new Set();

function projectQuotaHtml(account) {
  const codex = account?.runner === 'gpt';
  if (!codex && account?.client_id !== 'antigravity') return '暂不支持查询额度';
  const {id, status} = account;
  if (['needs_login', 'logging_in', 'blocked', 'missing'].includes(status)) return '暂无法查询额度';
  if (codex) {
    const cached = codexQuotaHtml(id);
    if (cached) return cached;
  }
  const busy = checkingQuotas.has(id);
  const detail = codex ? '额度待查询' : account.detail || '暂未取得额度';
  return `<div class="ins-row"><span>${escapeHtml(detail)}</span>
    <button type="button" class="link-btn" data-quota-refresh="${escapeHtml(id)}" ${busy ? 'disabled' : ''}>
      ${busy ? '查询中…' : '刷新额度'}</button></div>`;
}

function projectSeatHtml(seat) {
  const aid = seat.project_agent_id || seat.agent_id;
  const agent = getAgentById(aid);
  const src = agent?.source_config || {};
  const inherited = state.chatData.members?.find(m => m.runner === seat.agent_id)?.settings;
  const opts = {...inherited, ...src.params, ...seat.project_overrides, ...seat.overrides};
  const cached = state.modelsBySeat.get(`${state.activeChatId}:${seat.id}`);
  const catalog = cached?.agent_id === aid ? cached : state.modelsByAgent.get(aid);
  const providerId = opts.provider_id || src.provider_id || catalog?.provider_id;
  const provider = providerId && state.providers.find(p => p.id === providerId);
  const accountId = opts.account_id || src.account_id || catalog?.login_account_id || agent?.login_account_id;
  const selected = !providerId && state.accounts.find(a => a.id === accountId);
  const account = selected?.login_account_id ? state.accounts.find(a => a.id === selected.login_account_id) : selected;
  const local = state.clients.find(c => c.agent_id === aid);
  const status = accountId && !providerId ? account?.status || 'unknown' :
    local?.login_status || (providerId === catalog?.provider_id || !providerId ? catalog?.login_status : null);
  const identity = seatIdentity(seat, opts.model);
  const title = provider && agent?.source_kind !== 'custom_cli' ? `${provider.name} @${seat.id}` : identity.title;
  const effort = opts.effort || agent?.effort || 'auto';
  const label = title === identity.title && (provider?.name || catalog?.provider_name ||
    (account?.label !== identity.client && account?.label));
  const auth = [label, status && (LOGIN_LABELS[status] || status)].filter(Boolean).join(' · ');
  return `<div class="compact-sync-item" data-project-seat="${escapeHtml(seat.id)}">
    <div class="compact-sync-row">
      <div class="card-actor">${actorBadgeHtml(seat, 'xs')}<span class="card-actor-name">${escapeHtml(title)}</span></div>
      <button type="button" class="link-btn" data-configure-seat="${escapeHtml(seat.id)}">配置席位</button>
    </div>
    <div class="compact-sync-note">${escapeHtml(identity.modelName)} · ${escapeHtml(EFFORT_LABELS[effort] || effort)}</div>
    ${auth ? `<div class="compact-sync-note">${escapeHtml(auth)}</div>` : ''}
    <div class="compact-sync-note">${!providerId && accountId && !account ? '账号信息待确认，暂无法查询额度' : projectQuotaHtml(account)}</div>
  </div>`;
}

function renderProjectTab(body, proj, projectSeats) {
  const mcpEntries = Object.entries(proj.mcp_servers || {});
  const nativeData = state.projectNativeSessions.get(proj.id);
  const runs = (state.chatData?.runs || []).slice().reverse();

  const runsHtml = runs.length
    ? runs
        .slice(0, 15)
        .map((r) => {
          const dur = r.duration_ms ? `${(r.duration_ms / 1000).toFixed(1)}s` : '—';
          const stCls =
            r.status === 'completed'
              ? 'ready'
              : ['failed', 'interrupted', 'needs_review'].includes(r.status)
                ? 'err'
                : 'warn';
          return `<div class="compact-run-row">
            <div style="min-width:0">
              <div class="compact-run-title">${escapeHtml(r.participant_id || r.actor)} · ${escapeHtml(runLabel(r))}</div>
              <div class="mono compact-run-sub">${escapeHtml(r.model_used || r.model_requested || '默认')} · ${dur}</div>
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
              <span class="sync-badge ${stCls}">${escapeHtml(RUN_STATUS_LABELS[r.status] || r.status)}</span>
              <button type="button" class="link-btn" data-inspect-run="${r.id}">详情</button>
            </div>
          </div>`;
        })
        .join('')
    : `<div class="card-actor-role">暂无运行记录。</div>`;

  body.innerHTML = `
    <div class="card">
      <div class="card-head">
        <span class="ins-label">${escapeHtml(proj.name)}</span>
        <div style="display:flex;gap:8px">
          <button type="button" class="link-btn" id="ins-copy-path">复制路径</button>
          <button type="button" class="link-btn" id="ins-edit-proj">编辑</button>
        </div>
      </div>
      <div class="path-box">${escapeHtml(proj.path)}</div>
      ${
        proj.git_error
          ? `<div class="form-error">Git 未就绪：${escapeHtml(proj.git_error)}</div>`
          : `<div class="ins-row" style="font-size:11.5px"><span class="card-actor-role">Git 状态</span><span style="color:${
              proj.git_pending ? 'var(--warn)' : 'var(--ok)'
            }">${proj.git_pending ? '待首次提交' : '已就绪'}</span></div>`
      }
    </div>

    <div class="card" style="gap:8px">
      <div class="ins-row">
        <span class="ins-label">项目资料库与席位授权</span>
        <button type="button" class="link-btn" id="ins-lib-root">资料库根目录</button>
      </div>
      <div class="card-actor-role">跨群共享图片、文档、压缩包并精细授权可见席位，支持断点续传与 SHA-256 校验。</div>
      <button type="button" class="btn btn-secondary btn-sm btn-full" id="ins-open-lib">打开项目资料库 & 权限管理</button>
    </div>

    <div class="card" style="gap:6px">
      <div class="ins-row">
        <span class="ins-label">本群席位与额度（${projectSeats.length}）</span>
        <button type="button" class="link-btn" id="ins-accounts">模型与账号</button>
      </div>
      <div class="compact-sync-list">${projectSeats.join('') ||
        `<div class="card-actor-role">${state.chatData?.chat ? '本群还没有席位，请在「成员」中添加。' : '选择群聊后查看席位配置与额度。'}</div>`}</div>
    </div>

    <details class="clean-fold">
      <summary>最近运行记录（${runs.length}）</summary>
      <div class="clean-fold-body">${runsHtml}</div>
    </details>

    <details class="clean-fold">
      <summary>MCP（${mcpEntries.length}）与本机历史会话</summary>
      <div class="clean-fold-body">
        ${
          mcpEntries.length
            ? mcpEntries
                .map(
                  ([name, cfg]) => `<div class="kv-box" style="display:flex;justify-content:space-between;gap:8px">
                    <strong class="mono" style="font-size:11px">${escapeHtml(name)}</strong>
                    <span class="mono" style="font-size:11px;color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(
                      cfg.url || [cfg.command, ...(cfg.args || [])].join(' '),
                    )}</span>
                  </div>`,
                )
                .join('')
            : `<div class="card-actor-role">暂无项目级 MCP。</div>`
        }
        <div class="ins-row" style="margin-top:4px">
          <span class="card-actor-role">本机 CLI 历史会话</span>
          <button type="button" class="link-btn" id="ins-scan-native">扫描</button>
        </div>
        ${
          nativeData
            ? nativeData.sessions.length
              ? nativeData.sessions
                  .slice(0, 6)
                  .map(
                    (s) => `<div class="kv-box" style="display:flex;justify-content:space-between;gap:6px;align-items:center">
                      <span class="mono" style="font-size:10.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(
                        s.runner,
                      )} · ${escapeHtml(s.native.slice(0, 14))}…</span>
                      <button type="button" class="link-btn" data-copy-native="${escapeHtml(
                        buildResumeCommand(s.runner, s.native, proj, nativeData.launchers, s.account_id),
                      )}">复制命令</button>
                    </div>`,
                  )
                  .join('')
              : `<div class="card-actor-role">暂无历史原生会话。</div>`
            : ''
        }
      </div>
    </details>
  `;

  body.querySelector('#ins-copy-path').onclick = () => copyText(proj.path, '已复制工作目录');
  body.querySelector('#ins-edit-proj').onclick = () => hooks.onEditProject(proj);
  body.querySelector('#ins-open-lib')?.addEventListener('click', () => {
    void openProjectLibraryModal(proj.id);
  });
  body.querySelector('#ins-lib-root')?.addEventListener('click', () => {
    setDrawers({});
    hooks.onOpenHub('library');
  });
  body.querySelector('#ins-accounts').onclick = () => {
    setDrawers({});
    hooks.onOpenHub('accounts');
  };
  body.querySelectorAll('[data-configure-seat]').forEach((b) => {
    b.onclick = () => {
      state.expandedSeatId = b.dataset.configureSeat;
      state.seatParamScope = 'seat';
      switchInspectorTab('seats');
      body.querySelector('.seat-acc.open')?.scrollIntoView({block:'nearest'});
    };
  });
  body.querySelectorAll('[data-quota-refresh]').forEach((b) => {
    b.onclick = async () => {
      const id = b.dataset.quotaRefresh;
      const account = state.accounts.find(a => a.id === id);
      if (!account || checkingQuotas.has(id)) return;
      checkingQuotas.add(id);
      try {
        const codex = account.runner === 'gpt';
        const request = codex ? readCodexQuota(id, true) : api.accountCheck(id);
        renderInspector(true);
        await request;
        if (!codex) await hooks.onRefreshSources();
      } catch (err) {
        toast('额度查询失败，' + err.message);
      } finally {
        checkingQuotas.delete(id);
        if (state.inspectorTab === 'project') renderInspector(true);
      }
    };
  });
  body.querySelectorAll('[data-inspect-run]').forEach((btn) => {
    btn.onclick = () => void openRunDetailModal(btn.dataset.inspectRun);
  });
  body.querySelector('#ins-scan-native').onclick = async () => {
    try {
      const res = await api.getProjectNativeSessions(proj.id);
      state.projectNativeSessions.set(proj.id, res);
      renderInspector(true);
      toast(`发现 ${res.sessions.length} 条原生会话`);
    } catch (err) {
      toast(err.message);
    }
  };
  body.querySelectorAll('[data-copy-native]').forEach((b) => {
    b.onclick = () => copyText(b.dataset.copyNative, '已复制续聊命令');
  });
}

const activatingProjects = new Set();
export async function activateProject(pid) {
  if (activatingProjects.has(pid)) return;
  activatingProjects.add(pid);
  try {
    const original = state.projectDetails.get(pid);
    const updated = await api.activateProject(pid);
    if (state.projectDetails.get(pid) === original) state.projectDetails.set(pid, updated);
    else if (pid === state.activeProjectId) {
      // The catalog can finish while activation is still in flight.
      const current = state.projectDetails.get(pid);
      const fresh = await api.getProject(pid);
      if (state.projectDetails.get(pid) === current) state.projectDetails.set(pid, fresh);
    }
    if (pid === state.activeProjectId && state.chatData && !state.chatData.events.length) await hooks.onRefreshChat();
  } catch (err) {
    if (pid === state.activeProjectId) toast('项目初始化失败，' + err.message);
  } finally {
    activatingProjects.delete(pid);
    if (pid === state.activeProjectId) renderInspector();
  }
}

// ==================== MODALS: SEAT ADD/EDIT, SESSIONS, RUN EVIDENCE ====================
export function openSeatModal(existing, preselected, onJoined) {
  const isEdit = Boolean(existing?.id);
  const cid = state.activeChatId;
  const boundId = existing?.agent_id || preselected?.id || state.agents[0]?.id;
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${isEdit ? `编辑成员 · @${escapeHtml(existing.id)}` : '添加群聊成员'}</h2>
        <p class="modal-sub">${onJoined ? '加入群聊后自动选中为当前步骤的执行席位' : '同一 Agent 可添加多个席位，分别配置模型和职责'}</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="seat-form" class="modal-body">
      <div id="seat-err" class="form-error" hidden></div>
      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="sf-id">成员 ID（@点名用）</label>
          <input id="sf-id" class="input mono" type="text" required pattern="[\\w.\\-]{1,60}" placeholder="如 architect" value="${escapeHtml(
            existing?.id || '',
          )}" ${isEdit ? 'disabled' : ''} />
        </div>
        <div class="field-group">
          <label class="ins-label" for="sf-tag">显示名称</label>
          <input id="sf-tag" class="input" type="text" required maxlength="80" placeholder="如 架构师" value="${escapeHtml(
            existing?.display_tag || '',
          )}" />
        </div>
      </div>
      <div class="field-group">
        <div class="field-head">
          <label class="ins-label" for="sf-agent">绑定 Agent</label>
          <button type="button" class="link-btn" id="sf-go-hub">去模型与账号中心新增 →</button>
        </div>
        <select id="sf-agent" class="select">
          ${state.agents
            .map(
              (a) =>
                `<option value="${escapeHtml(a.id)}" ${boundId === a.id ? 'selected' : ''}>${escapeHtml(
                  agentLabel(a),
                )} (${escapeHtml(SOURCE_KIND_LABELS[a.source_kind] || a.source_kind || 'cli')}${
                  a.model ? ' · ' + escapeHtml(a.model) : ''
                })</option>`,
            )
            .join('')}
        </select>
      </div>
      ${!isEdit ? `<div class="field-group">
        <label class="ins-label" for="sf-model">本席位模型</label>
        <select id="sf-model" class="select"><option value="">跟随默认模型</option></select>
      </div>` : ''}
      <div class="field-group">
        <label class="ins-label" for="sf-role">职责说明（可选）</label>
        <textarea id="sf-role" class="textarea" rows="3" maxlength="4000" placeholder="如：负责接口兼容性与并发安全审查">${escapeHtml(
          existing?.role_in_chat || '',
        )}</textarea>
      </div>
      <label class="clean-check">
        <input id="sf-indisc" type="checkbox" ${existing ? (existing.in_discussion ? 'checked' : '') : onJoined ? '' : 'checked'} />
        <span>参与基础流程讨论（画布按步骤选择的席位执行）</span>
      </label>
    </form>
    <div class="modal-foot">
      ${isEdit ? `<button type="button" class="btn btn-danger btn-sm" id="sf-remove">移出成员</button>` : '<span></span>'}
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="seat-form" class="btn btn-primary" id="sf-submit">${isEdit ? '保存' : onJoined ? '加入并选中' : '加入群聊'}</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const select = dialog.querySelector('#sf-agent');
      const model = dialog.querySelector('#sf-model');
      const id = dialog.querySelector('#sf-id');
      const unavailable = new Set((state.chatData?.participants || []).map(p => p.id));
      const suggestId = base => {
        let next = base;
        for (let n = 2; unavailable.has(next); n++) next = `${base}-${n}`;
        return next;
      };
      if (!isEdit) {
        const tag = dialog.querySelector('#sf-tag');
        let lastId = '', lastTag = '';
        const suggest = async () => {
          const a = getAgentById(select.value);
          if (!a) return;
          const base = a.name.toLowerCase().replace(/[^\w.-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 50) || 'agent';
          const next = suggestId(base);
          const nextTag = next === base ? a.name : a.name.slice(0,70) + ' ' + next.slice(base.length + 1);
          if (!id.value || id.value === lastId) id.value = next;
          if (!tag.value || tag.value === lastTag) tag.value = nextTag;
          lastId = next;
          lastTag = nextTag;
          model.innerHTML = '<option value="">跟随默认模型</option>';
          if (!state.modelsByAgent.has(a.id)) await hooks.onLoadModels([a.id]);
          if (state.activeChatId !== cid || select.value !== a.id || dialog.querySelector('#sf-agent') !== select) return;
          const models = state.modelsByAgent.get(a.id)?.models || [];
          model.innerHTML += models.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name || m.id)}</option>`).join('');
        };
        select.onchange = suggest;
        suggest();
      }
      dialog.querySelector('#sf-go-hub').onclick = () => {
        closeModal();
        setDrawers({});
        hooks.onOpenHub('agents');
      };
      const rmBtn = dialog.querySelector('#sf-remove');
      if (rmBtn) {
        rmBtn.onclick = async () => {
          rmBtn.disabled = true;
          try {
            await api.removeParticipant(cid, existing.id);
            if (state.activeChatId !== cid) return;
            await hooks.onRefreshChat();
            closeModal();
            toast(`已移出 @${existing.id}`);
          } catch (err) {
            const errBox = dialog.querySelector('#seat-err');
            errBox.textContent = err.message;
            errBox.hidden = false;
            rmBtn.disabled = false;
          }
        };
      }
      dialog.querySelector('#seat-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#seat-err');
        const btn = dialog.querySelector('#sf-submit');
        if (btn.disabled) return;
        errBox.hidden = true;
        btn.disabled = true;
        try {
          const payload = {
            agent_id: dialog.querySelector('#sf-agent').value,
            display_tag: dialog.querySelector('#sf-tag').value.trim(),
            role_in_chat: dialog.querySelector('#sf-role').value.trim(),
            in_discussion: dialog.querySelector('#sf-indisc').checked,
          };
          if (isEdit) {
            if (payload.agent_id !== existing.agent_id) {
              // The old account and model may not exist on the replacement client.
              payload.overrides = {account_id:null, provider_id:null, model:null, effort:null};
            }
            await api.patchParticipant(cid, existing.id, payload);
          } else {
            payload.id = id.value.trim();
            if (model.value) payload.overrides = {model:model.value};
            await api.addParticipant(cid, payload);
          }
          const seatId = isEdit ? existing.id : payload.id;
          if (state.activeChatId !== cid) return;
          state.expandedSeatId = seatId;
          await hooks.onRefreshChat();
          if (state.activeChatId !== cid) return;
          if (dialog.querySelector('#sf-agent') === select) closeModal();
          renderInspector(true);
          toast(isEdit ? '成员已更新' : `已加入群聊：@${payload.id}`);
          if (!isEdit) onJoined?.(seatId);
          void loadSeatModels(cid, seatId, { force: true, discover: true });
        } catch (err) {
          errBox.textContent = err.message;
          if (!isEdit && err.status === 409 && err.message.includes('席位 ID 已使用')) {
            unavailable.add(id.value.trim());
            id.value = suggestId(id.value.trim().replace(/-\d+$/, '').slice(0, 50) || 'agent');
            errBox.textContent += '，已建议新 ID，确认后再加入。';
            id.focus();
          }
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

async function openSeatSessionsModal(seatId) {
  const cid = state.activeChatId;
  const seat = getParticipantById(seatId);
  const proj = state.projectDetails.get(state.activeProjectId);
  let sessions = [];
  let projectSessions = [];
  let connection, launchers;
  try {
    const [sRes, pRes] = await Promise.all([
      api.fetchParticipantSessions(cid, seatId),
      api.getProjectNativeSessions(state.activeProjectId).catch(() => ({ sessions: [] })),
    ]);
    if (cid !== state.activeChatId) return;
    sessions = sRes.sessions || [];
    connection = sRes;
    launchers = pRes.launchers;
    projectSessions = (pRes.sessions || []).filter(
      (x) => x.runner === sRes.native_runner && (x.account_id || null) === sRes.native_account_id,
    );
  } catch (err) {
    toast('读取会话列表失败：' + err.message);
    return;
  }

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">原生会话 · ${escapeHtml(seat?.display_tag || seatId)}</h2>
        <p class="modal-sub">切换、新建、重建，或绑定本机已有 CLI 原生会话</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <div class="modal-body">
      <div id="ss-err" class="form-error" hidden></div>
      <div class="candidate-list">
        ${
          sessions
            .map((s) => {
              const routeNative =
                s.routes?.find((r) => r.route === connection.native_route)?.native ||
                (connection.legacy_native && (connection.native_runner === 'antigravity' ? s.account_native : s.native));
              return `<div class="candidate-row" style="padding:9px 12px">
                <div style="min-width:0">
                  <div class="card-actor-name">${escapeHtml(s.name)} ${s.active ? '<span class="pill contract">当前</span>' : ''}</div>
                  <div class="mono" style="font-size:10.5px;color:var(--text-muted)">${escapeHtml(
                    routeNative || '尚未绑定原生会话',
                  )}</div>
                </div>
                <div style="display:flex;gap:5px">
                  ${
                    routeNative && connection.native_runner && proj
                      ? `<button type="button" class="btn btn-ghost btn-xs" data-ss-copy="${escapeHtml(
                          buildResumeCommand(connection.native_runner, routeNative, proj, launchers, connection.native_account_id),
                        )}">复制命令</button>`
                      : ''
                  }
                  ${
                    !s.active
                      ? `<button type="button" class="btn btn-secondary btn-xs" data-ss-switch="${escapeHtml(s.name)}">切换</button>`
                      : ''
                  }
                </div>
              </div>`;
            })
            .join('') || '<div class="candidate-row">暂无会话</div>'
        }
      </div>

      <form id="ss-new-form" class="form-grid-2">
        <input id="ss-name" class="input" type="text" required maxlength="60" placeholder="新会话名称" />
        <div style="display:flex;gap:6px">
          <button type="submit" class="btn btn-primary btn-sm">新建并切换</button>
          <button type="button" class="btn btn-secondary btn-sm" id="ss-rebuild">重建</button>
        </div>
      </form>

      ${
        projectSessions.length
          ? `<div class="field-group">
              <span class="ins-label">绑定本机已有会话（${projectSessions.length}）</span>
              <div style="display:flex;gap:6px">
                <select id="ss-bind-sel" class="select mono">
                  ${projectSessions
                    .map((ps) => `<option value="${escapeHtml(ps.native)}">${escapeHtml(ps.runner)} · ${escapeHtml(ps.native)}</option>`)
                    .join('')}
                </select>
                <button type="button" class="btn btn-secondary btn-sm" id="ss-bind-btn">绑定</button>
              </div>
            </div>`
          : ''
      }
    </div>
    <div class="modal-foot">
      <span></span>
      <button type="button" class="btn btn-primary" data-close-modal>关闭</button>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const errBox = dialog.querySelector('#ss-err');
      const runOp = async (payload, okMsg) => {
        errBox.hidden = true;
        try {
          await api.mutateParticipantSession(cid, seatId, payload);
          await hooks.onRefreshChat();
          closeModal();
          toast(okMsg);
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
        }
      };
      dialog.querySelectorAll('[data-ss-copy]').forEach((b) => {
        b.onclick = () => copyText(b.dataset.ssCopy, '已复制续聊命令');
      });
      dialog.querySelectorAll('[data-ss-switch]').forEach((b) => {
        b.onclick = () => void runOp({ action: 'switch', name: b.dataset.ssSwitch }, `已切换到「${b.dataset.ssSwitch}」`);
      });
      dialog.querySelector('#ss-new-form').onsubmit = (e) => {
        e.preventDefault();
        const name = dialog.querySelector('#ss-name').value.trim();
        if (name) void runOp({ action: 'new', name }, `已新建并切换到「${name}」`);
      };
      dialog.querySelector('#ss-rebuild').onclick = () => void runOp({ action: 'rebuild' }, '已重建原生会话绑定');
      dialog.querySelector('#ss-bind-btn')?.addEventListener('click', () => {
        const native = dialog.querySelector('#ss-bind-sel').value;
        void runOp({ action: 'bind', native, name: '导入-' + native.slice(0, 8) }, '已绑定本机已有原生会话');
      });
    },
  );
}

export async function openRunDetailModal(runId) {
  try {
    const run = await api.getRun(runId);
    const usage = run.token_usage ? JSON.stringify(run.token_usage) : '—';
    const effParams = run.effective_params ? JSON.stringify(run.effective_params, null, 2) : '—';
    const injectedSkills = Array.isArray(run.injected_skill_ids) ? run.injected_skill_ids : [];
    openModal(
      `
      <div class="modal-head">
        <div>
          <h2 class="modal-title">运行详情 · Run #${run.id}</h2>
          <p class="modal-sub">${escapeHtml(run.actor)} · ${escapeHtml(runLabel(run))} · ${escapeHtml(run.status)}</p>
        </div>
        <button type="button" class="icon-btn" data-close-modal>✕</button>
      </div>
      <div class="modal-body">
        <div class="kv-grid">
          <div class="kv-box"><div class="kv-label">Agent</div><div class="kv-val">${escapeHtml(run.agent_id || '—')}</div></div>
          <div class="kv-box"><div class="kv-label">耗时</div><div class="kv-val">${run.duration_ms ? run.duration_ms + ' ms' : '—'}</div></div>
          <div class="kv-box"><div class="kv-label">请求模型</div><div class="kv-val">${escapeHtml(run.model_requested || '默认')}</div></div>
          <div class="kv-box"><div class="kv-label">实测模型</div><div class="kv-val">${escapeHtml(run.model_used || '未回报')}</div></div>
          <div class="kv-box"><div class="kv-label">强度</div><div class="kv-val">${escapeHtml(String(run.effort_used || run.effort_requested || 'auto'))}</div></div>
          <div class="kv-box"><div class="kv-label">Token</div><div class="kv-val" title="${escapeHtml(usage)}">${escapeHtml(usage)}</div></div>
        </div>
        <div class="field-group">
          <span class="ins-label">已送达 Skill 文件夹（${injectedSkills.length}）</span>
          <div class="path-box">${escapeHtml(injectedSkills.length ? injectedSkills.join('\n') : '无（未命中规则或请求未发出）')}</div>
        </div>
        <div class="field-group">
          <span class="ins-label">生效参数快照</span>
          <pre class="path-box" style="margin:0;max-height:180px;overflow:auto">${escapeHtml(effParams)}</pre>
        </div>
        ${run.error ? `<div class="form-error">${escapeHtml(run.error)}</div>` : ''}
      </div>
      <div class="modal-foot">
        <span class="mono" style="font-size:11px;color:var(--text-muted)">Run #${run.id}</span>
        <button type="button" class="btn btn-primary" data-close-modal>关闭</button>
      </div>
      `,
      (d) => d.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal)),
    );
  } catch (err) {
    toast('读取运行详情失败：' + err.message);
  }
}

// ==================== PRIVATE WHISPER DRAWER ====================
export async function openPrivateDrawer(seatId) {
  if (!state.activeChatId) return;
  closePrivateDrawer();
  const session = privateSession;
  state.privateSeat = seatId;
  hooks.onPrivateSeatChanged();
  const seat = getParticipantById(seatId);
  $('private-title').innerHTML = `${actorBadgeHtml(seatId, 'sm')} <span>私聊 · ${escapeHtml(seat?.display_tag || seatId)}</span>`;
  $('private-drawer').hidden = false;
  $('private-input').value = privateTexts.get(privateDraftKey()) || '';
  $('private-timeline').textContent = '加载私聊中…';
  hooks._renderPrivateDraftBar?.();
  $('private-input').focus();
  await refreshPrivateDrawer();
  if (session !== privateSession || !state.privateData) return;
  const lastSeq = state.privateData.cursor ?? state.privateData.events.at(-1)?.id ?? 0;
  let reconnecting = false;
  state.privateStream = openSseStream(
    `/api/chats/${encodeURIComponent(state.activeChatId)}/participants/${encodeURIComponent(seatId)}/events?after=${lastSeq}`,
    {
      onState(status) {
        if (session !== privateSession) return;
        if (status === 'reconnecting') reconnecting = true;
        if (reconnecting && status === 'live') {
          reconnecting = false;
          void refreshPrivateDrawer();
        }
      },
      onEvent(type, event) {
        if (session !== privateSession || ['delta','reasoning_delta','review_read'].includes(event.kind)) return;
        if (!privateRefreshTimer) privateRefreshTimer = setTimeout(() => {
          privateRefreshTimer = null;
          if (session === privateSession) void refreshPrivateDrawer();
        }, 120);
      },
    },
  );
}

export function closePrivateDrawer() {
  const key = privateDraftKey();
  if (key) {
    const text = $('private-input').value;
    if (text) privateTexts.set(key, text);
    else privateTexts.delete(key);
  }
  privateSession++;
  clearTimeout(privateRefreshTimer);
  privateRefreshTimer = null;
  privateRefresh = null;
  state.privateStream?.close();
  state.privateStream = null;
  state.privateData = null;
  state.privateSeat = null;
  $('private-input').value = '';
  $('private-timeline').replaceChildren();
  $('private-attachments').replaceChildren();
  hooks.onPrivateSeatChanged();
  $('private-drawer').hidden = true;
}

export async function refreshPrivateDrawer() {
  const cid = state.activeChatId;
  const seat = state.privateSeat;
  if (!cid || !seat) return;
  if (privateRefresh) {
    privateRefresh.again = true;
    return privateRefresh.promise;
  }
  const job = {again:false};
  privateRefresh = job;
  job.promise = readPrivateDrawer(cid, seat, privateSession).finally(() => {
    if (privateRefresh !== job) return;
    privateRefresh = null;
    if (job.again) return refreshPrivateDrawer();
  });
  return job.promise;
}

async function readPrivateDrawer(cid, seat, session) {
  try {
    const data = await api.getParticipantPrivate(cid, seat);
    if (session !== privateSession || cid !== state.activeChatId || seat !== state.privateSeat) return;
    state.privateData = data;
    state.privateStream?.updateCursor(data.cursor);
    renderPrivateTimeline();
  } catch (err) {
    if (session !== privateSession) return;
    const box = $('private-timeline');
    if (!state.privateData) box.replaceChildren();
    const retry = box.querySelector('[data-private-retry]') || document.createElement('button');
    retry.type = 'button';
    retry.className = 'btn btn-secondary btn-sm';
    retry.dataset.privateRetry = '';
    retry.textContent = '私聊未更新，点击重试';
    retry.title = err.message;
    retry.onclick = () => void openPrivateDrawer(seat);
    box.append(retry);
  }
}

function renderPrivateTimeline() {
  const box = $('private-timeline');
  const pinned = box.scrollHeight - box.clientHeight - box.scrollTop < 80;
  const top = box.scrollTop;
  const events = (state.privateData?.events || []).filter((e) => e.kind !== 'delta' && e.kind !== 'reasoning_delta');
  const runs = state.privateData?.runs || [];
  const deliveries = state.privateData?.attachment_deliveries || [];
  const activeRun = runs.find((r) => Object.hasOwn(ACTIVE_RUN_STATUSES, r.status));

  if (!events.length && !activeRun) {
    box.innerHTML = `<div class="ins-empty">暂无私聊记录，发送内容仅该成员可见。</div>`;
    return;
  }

  const deliveriesByEvent = new Map();
  for (const d of deliveries) {
    const key = Number(d.event_id);
    if (!deliveriesByEvent.has(key)) deliveriesByEvent.set(key, []);
    deliveriesByEvent.get(key).push(d);
  }

  const answers = new Map(events.filter(e => e.event_type === 'native_approval_answer').map(e => [e.refs?.[0], e]));
  box.innerHTML =
    events.filter(e => e.event_type !== 'native_approval_answer')
      .map((ev) => {
        if (ev.event_type === 'native_approval') {
          const id = ev.seq || ev.id;
          const run = runs.find(r => r.id === ev.run_id);
          return `<article class="question-card">${nativeApprovalHtml(ev, answers.get(id), run?.status, state.answeringQuestions.has(id))}</article>`;
        }
        const isUser = ev.actor === 'user';
        const seq = ev.seq || ev.id;
        const canPublish = !isUser && ev.kind === 'whisper';
        const atts = Array.isArray(ev.attachments) ? ev.attachments : [];
        const evDeliveries = deliveriesByEvent.get(Number(seq)) || [];
        const attHtml = atts.length
          ? `<div class="msg-attachments">
              ${atts
                .map((a) => {
                  const dList = evDeliveries.filter((d) => d.attachment_id === a.id);
                  const dBadges = dList
                    .map((d) => {
                      const [lbl, cls] = DELIVERY_STATUS_META[d.status] || [d.status, ''];
                      return `<span class="pill ${cls}" title="${escapeHtml(d.error || d.detail || '')}">@${escapeHtml(d.participant_id)}: ${escapeHtml(
                        lbl,
                      )}</span>`;
                    })
                    .join('');
                  const sz = a.size ?? a.size_bytes;
                  return `<div class="msg-att-row">
                    <span class="msg-att-name" title="${escapeHtml(a.name || a.id)}">📎 ${escapeHtml(a.name || a.id)}</span>
                    ${sz != null ? `<span class="mono msg-att-meta">${escapeHtml(formatBytes(sz))}</span>` : ''}
                    <button type="button" class="link-btn" data-priv-att-open="${seq}:${escapeHtml(a.id)}">查看/下载</button>
                    <button type="button" class="link-btn" data-priv-att-fwd="${seq}:${escapeHtml(a.id)}">转交</button>
                    ${dBadges ? `<span class="att-delivery-row">${dBadges}</span>` : ''}
                  </div>`;
                })
                .join('')}
            </div>`
          : '';
        return `<div class="private-msg${isUser ? ' from-user' : ''}" ${ev.run_id ? `data-run-id="${ev.run_id}"` : ''}>
          <div class="ins-row" style="margin-bottom:5px;font-size:11px;color:var(--text-muted)">
            <strong>${isUser ? '你' : escapeHtml(ev.author_tag || ev.actor)}</strong>
            <span class="mono">#${seq} · ${escapeHtml(formatTime(ev.created_at))}</span>
          </div>
          ${ev.text ? `<div class="md-body">${renderMarkdown(ev.text)}</div>` : ''}
          ${attHtml}
          <div style="margin-top:8px;display:flex;justify-content:flex-end;gap:6px">
            <button type="button" class="btn btn-ghost btn-xs" data-priv-fwd-msg="${seq}">转交…</button>
            ${
              canPublish
                ? `<button type="button" class="btn btn-secondary btn-xs" data-publish-seq="${seq}">公开到群聊</button>`
                : ''
            }
          </div>
        </div>`;
      })
      .join('') +
    (activeRun
      ? `<div class="private-msg" style="border-style:dashed;color:var(--text-muted);font-size:12px">● ${escapeHtml(
          state.privateSeat,
        )} 正在处理…</div>`
      : '');

  box.querySelectorAll('[data-publish-seq]').forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await api.publishPrivateEvent(state.activeChatId, Number(btn.dataset.publishSeq));
        await hooks.onRefreshChat();
        toast('已公开到群聊');
      } catch (err) {
        toast(err.message);
        btn.disabled = false;
      }
    };
  });
  box.querySelectorAll('[data-priv-att-open]').forEach((btn) => {
    btn.onclick = () => {
      const [seqStr, attId] = btn.dataset.privAttOpen.split(':');
      const ev = events.find((e) => String(e.seq || e.id) === seqStr);
      const att = ev?.attachments?.find((a) => a.id === attId);
      if (!att) return;
      openAttachmentPreviewModal({
        url: api.chatAttachmentUrl(state.activeChatId, att.id, {
          event_id: Number(seqStr),
          participant: state.privateSeat,
        }),
        name: att.name,
        mime: att.mime,
        size: att.size ?? att.size_bytes ?? null,
        sha256: att.sha256 || null,
      });
    };
  });
  box.querySelectorAll('[data-priv-att-fwd]').forEach((btn) => {
    btn.onclick = () => {
      const [seqStr, attId] = btn.dataset.privAttFwd.split(':');
      const ev = events.find((e) => String(e.seq || e.id) === seqStr);
      if (!ev) return;
      openForwardModal({
        chatId: state.activeChatId,
        event: ev,
        fromParticipant: state.privateSeat,
        preselectedIds: [attId],
        onForwarded: async () => {
          await Promise.all([refreshPrivateDrawer(), hooks.onRefreshChat()]);
        },
      });
    };
  });
  box.querySelectorAll('[data-priv-fwd-msg]').forEach((btn) => {
    btn.onclick = () => {
      const ev = events.find((e) => String(e.seq || e.id) === btn.dataset.privFwdMsg);
      if (!ev) return;
      openForwardModal({
        chatId: state.activeChatId,
        event: ev,
        fromParticipant: state.privateSeat,
        onForwarded: async () => {
          await Promise.all([refreshPrivateDrawer(), hooks.onRefreshChat()]);
        },
      });
    };
  });
  box.scrollTop = pinned ? box.scrollHeight : top;
}
