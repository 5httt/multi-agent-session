'use strict';

import { api } from './api.js';
import { loginLink, openNativeLoginDialog } from './login_dialog.js';
import { renderLibraryHubTab } from './library.js';
import { mountClientDownloads } from './client_downloads.js';
import { escapeHtml } from './markdown.js';
import {
  $,
  BRAND,
  EFFORT_LABELS,
  IMAGE_CAP_LABELS,
  LOGIN_LABELS,
  PROTOCOL_LABELS,
  SOURCE_KIND_LABELS,
  actorBadgeHtml,
  agentLabel,
  closeModal,
  normalizeModelsResponse,
  openModal,
  state,
  toast,
} from './state.js';

// 暂停网页直接导入。保留旧绑定的模型目录、会话和派发能力。
export const DIRECT_API_IMPORT = false;
const loginRequests = new Map();
const pendingLogins = new Set();
const selectedLoginMethods = new Map();
const awaitingBrowserReturn = new Set();
const localChecks = new Set();
const initialClientChecks = new Set();
const codexQuotas = new Map();
const discoverErrors = new Map(); // candidate_id -> error message from verify / verify+import
let pollingAccounts = false;
let hooks = {
  onCatalogChanged: () => {},
  onRenderAll: () => {},
};

export function initHub(callbacks) {
  hooks = { ...hooks, ...callbacks };
  window.addEventListener('focus', () => {
    for (const aid of awaitingBrowserReturn) {
      awaitingBrowserReturn.delete(aid);
      if (state.clients.some(c => c.agent_id === aid && c.login_status === 'logging_in')) {
        void recheckLocalLogin(aid);
      }
    }
  });
  document.querySelectorAll('[data-hub-tab]').forEach((btn) => {
    if (btn.dataset.hubTab === 'providers') btn.hidden = !DIRECT_API_IMPORT;
    btn.onclick = () => switchHubTab(btn.dataset.hubTab);
  });
  $('btn-hub-discover').onclick = () => switchHubTab('discover', true);
  $('btn-hub-add-provider').hidden = !DIRECT_API_IMPORT;
  if (DIRECT_API_IMPORT) $('btn-hub-add-provider').onclick = () => openProviderModal(null);
  $('btn-hub-add-agent').onclick = () => openAgentModal(null);
}

export function switchHubTab(tab, rescan = false) {
  if (tab === 'providers' && !DIRECT_API_IMPORT) tab = 'accounts';
  state.hubTab = tab;
  document.querySelectorAll('[data-hub-tab]').forEach((b) => {
    b.classList.toggle('active', b.dataset.hubTab === tab);
    b.setAttribute('aria-selected', String(b.dataset.hubTab === tab));
  });
  if (tab === 'downloads') return mountClientDownloads($('hub-body'), () => switchHubTab('discover', true));
  renderHub();
  if (tab === 'accounts') void refreshLoginView();
  if (tab === 'accounts' || tab === 'agents') {
    // Check previously imported ACP clients once, never start a login on page load.
    for (const agent of state.agents) {
      const src = agent.source_config;
      if (agent.source_kind !== 'acp' || !src?.discovered_from ||
          !src.command?.includes(src.discovered_from) || initialClientChecks.has(agent.id)) continue;
      const client = state.clients.find(c => c.agent_id === agent.id);
      const stale = client?.catalog_stale && ['logged_in', 'available', 'needs_login'].includes(client.login_status);
      if (client?.login_status !== 'unknown' && !stale) continue;
      initialClientChecks.add(agent.id);
      void recheckLocalLogin(agent.id, false, true);
    }
  }
  if (tab === 'agents') {
    const missing = state.agents.map(a => a.id).filter(id => !state.modelsByAgent.has(id));
    if (missing.length) void loadAgentModels(missing).then(() => {
      if (state.view === 'hub' && state.hubTab === tab) renderHub();
    });
  }
  if (tab === 'discover' && (rescan || state.discoveredProfiles === null) && !state.discovering) {
    void runDiscover(rescan);
  }
}

let loginViewRevision = 0;
export async function refreshLoginView() {
  const revision = ++loginViewRevision;
  try {
    const { accounts, clients } = await api.listAccounts();
    if (revision !== loginViewRevision || state.view !== 'hub' || state.hubTab !== 'accounts') return;
    const changed = clients.filter(c => {
      if (!c.agent_id) return false;
      const cached = state.modelsByAgent.get(c.agent_id);
      return cached?.login_status !== c.login_status ||
        JSON.stringify(cached?.workbuddy_auth) !== JSON.stringify(c.workbuddy_auth);
    });
    if (!changed.length && JSON.stringify(accounts) === JSON.stringify(state.accounts) &&
        JSON.stringify(clients) === JSON.stringify(state.clients)) return;
    const catalogs = await Promise.allSettled(changed.map(async c =>
      [c.agent_id, normalizeModelsResponse(await api.getAgentModels(c.agent_id))]));
    if (revision !== loginViewRevision || state.view !== 'hub' || state.hubTab !== 'accounts') return;
    state.accounts = accounts;
    state.clients = clients;
    for (const item of catalogs) if (item.status === 'fulfilled') state.modelsByAgent.set(...item.value);
    renderRunnerDots();
    renderHub();
  } catch (err) {
    if (revision === loginViewRevision && state.view === 'hub' && state.hubTab === 'accounts') toast(err.message);
  }
}

export async function refreshSourcesData(agents = null) {
  ++loginViewRevision;
  const [agentsRes, providersRes, accountsRes] = await Promise.all([
    agents || api.listAgents(),
    api.listProviders().catch(() => ({ providers: [] })),
    api.listAccounts().catch(() => ({ accounts: [], clients: [] })),
  ]);
  state.agents = agentsRes.agents || [];
  state.runners = agentsRes.runners || [];
  state.providers = providersRes.providers || [];
  state.accounts = accountsRes.accounts || [];
  state.clients = accountsRes.clients || [];
}

export async function loadAgentModels(agentIds) {
  const unique = [...new Set(agentIds || state.agents.map((a) => a.id))];
  await Promise.all(
    unique.map(async (aid) => {
      try {
        const [modelsRes, capsRes] = await Promise.all([
          api.getAgentModels(aid),
          api.getAgentCapabilities(aid).catch(() => null),
        ]);
        state.modelsByAgent.set(aid, normalizeModelsResponse(modelsRes));
        const editor = $('ag-form');
        if (editor?.dataset.agent === aid) editor.dispatchEvent(new Event('catalogchange'));
        if (capsRes) state.capsByAgent.set(aid, capsRes);
      } catch {
        /* Keep cached model catalog on transient error. */
      }
    }),
  );
}

export function renderRunnerDots() {
  const box = $('sidebar-runner-dots');
  if (!box) return;
  const native = state.runners.map((info) => ({
    name: info.client_name || BRAND[info.runner]?.name || info.runner,
    status: !info.installed ? 'missing' : info.cli_status === 'blocked' ? 'blocked' : info.login,
    detail: info.catalog_pending ? '正在检查' : info.catalog_error || info.cli_detail,
  }));
  const registered = state.clients.filter((c) => c.agent_id).map((c) => ({
    name: c.client_name, status: c.login_status,
  }));
  box.innerHTML = [...native, ...registered].map(({name, status, detail}) => {
    const cls = ['logged_in','configured','available','not_required'].includes(status) ? 'ok' : status === 'missing' ? 'err' : 'warn';
    const tip = `${name} · ${detail || LOGIN_LABELS[status] || status || '待确认'}`;
    return `<span class="status-dot ${cls}" title="${escapeHtml(tip)}"></span>`;
  }).join('');
}

export function resumeLoginButton(owner) {
  const input = owner?.login_input;
  if (!input?.attempt_id || input.status === 'idle') return '';
  const label = ['submitted','cancelling'].includes(input.status) ? '查看授权状态' : '继续授权';
  return `<button type="button" class="btn btn-primary btn-xs" data-resume-login="${escapeHtml(input.attempt_id)}" data-login-label="${escapeHtml(input.label || owner.client_name || '')}">${label}</button>`;
}

export function loginButtonHtml(runner) {
  const info = state.runners.find((r) => r.runner === runner);
  if (!info?.installed) return '<span class="sync-badge err">未安装 CLI</span>';
  const resume = resumeLoginButton(info);
  if (resume) return resume;
  const action = loginRequests.get(runner)?.action;
  if (action === 'account' || action === 'api_key') {
    return '<button type="button" class="btn btn-secondary btn-xs" disabled>正在切换…</button>';
  }
  const ready = info.login === 'logged_in' || info.login === 'configured';
  if ((info.login_pending && (!ready || info.reauth_pending)) || action === 'login') {
    return `<button type="button" class="btn btn-secondary btn-xs" disabled>${
      info.login === 'logged_in' ? '正在完成登录…' : '等待授权…'
    }</button>`;
  }
  if (info.cli_status === 'checking' || action === 'check') {
    return '<button type="button" class="btn btn-secondary btn-xs" disabled>正在检查…</button>';
  }
  if (runner === 'gemini' && info.login === 'logged_in') {
    if (info.connection_mode === 'account') {
      return '<button type="button" class="btn btn-secondary btn-xs" data-check-cli="gemini">刷新账号额度</button>';
    }
    return `<button type="button" class="btn btn-secondary btn-xs" data-check-cli="gemini">${
      info.cli_status === 'blocked' ? '重新检查 CLI' : '检查 CLI 可用性'
    }</button>`;
  }
  if (ready) {
    return `<button type="button" class="btn btn-secondary btn-xs" data-check-login="${runner}">检查登录</button>`;
  }
  if (DIRECT_API_IMPORT && runner === 'gemini' && info.connection_mode === 'api_key') {
    return '<button type="button" class="btn btn-secondary btn-xs" data-gemini-key>配置 Gemini API Key</button>';
  }
  return `<button type="button" class="btn btn-primary btn-xs" data-login="${runner}">${
    info.login_error ? '重试登录' : '登录'
  } ${escapeHtml(info.client_name || BRAND[runner]?.name || runner)}</button>`;
}

export async function updateNativeLogin(runner, action = 'status', announce = false) {
  const previous = loginRequests.get(runner);
  if (previous && (action === 'status' || previous.action !== 'status')) return;
  const req = { action };
  if (runner === 'gpt' && action === 'login') codexQuotas.delete('gpt');
  loginRequests.set(runner, req);
  if (action !== 'status') {
    renderRunnerDots();
    if (state.view === 'hub') renderHub();
  }
  try {
    const switching = action === 'account' || action === 'api_key' || action === 'gemini_cli';
    const check =
      action === 'check' ||
      (announce && action === 'status' && state.runners.some((r) => r.runner === runner && r.connection_mode === 'account'));
    let result = switching
      ? await api.setGeminiConnection(action)
      : check
        ? await api.checkAgentCli(runner)
        : await api.agentLogin(runner, action === 'login');
    if (action === 'account' && result.login === 'needs_login') {
      result = { ...result, ...(await api.agentLogin(runner, true)) };
    }
    if (loginRequests.get(runner) !== req) return;
    if (action === 'login' || action === 'account') openNativeLoginDialog(result.login_input);
    const info = state.runners.find((r) => r.runner === runner);
    const wasPending = pendingLogins.has(runner) || info?.login_pending || info?.cli_status === 'checking';
    const pending = result.login_pending || result.cli_status === 'checking';
    if (pending) pendingLogins.add(runner);
    else pendingLogins.delete(runner);
    if (info) {
      state.runners = state.runners.map((row) => (row === info ? { ...row, ...result } : row));
    }
    const catalogChanged =
      switching || state.modelsByAgent.get(runner)?.revision !== result.model_revision || info?.login !== result.login;
    if (catalogChanged) {
      await Promise.all([refreshSourcesData(), loadAgentModels([runner])]);
    }
    if (catalogChanged || ['cli_status', 'cli_detail', 'login_pending'].some((key) => info?.[key] !== result[key])) {
      hooks.onCatalogChanged();
    }
    if (announce || (wasPending && !pending && state.view === 'hub')) {
      if (result.login_pending && result.login !== 'logged_in') {
        toast(`请在浏览器中完成 ${result.client_name || info?.client_name || runner} 授权，再回到工作台。`);
      } else if (result.login_error) {
        toast(result.login_error);
      } else if (result.cli_detail) {
        toast(result.cli_detail);
      } else if (!result.installed) {
        toast('未找到此 CLI。');
      } else {
        toast(`${result.client_name || info?.client_name || runner} · ${LOGIN_LABELS[result.login] || result.login}`);
      }
    }
  } catch (err) {
    if (loginRequests.get(runner) !== req) return;
    if (action === 'api_key' && err.message.includes('尚未配置 Gemini API Key')) {
      openGeminiKeyModal();
    } else if (announce) {
      toast(err.message);
    }
  } finally {
    if (loginRequests.get(runner) === req) {
      loginRequests.delete(runner);
      renderRunnerDots();
      if (state.view === 'hub') renderHub();
      hooks.onRenderAll();
    }
  }
}

export function pollPendingLogins() {
  if (document.hidden) return;
  for (const info of state.runners) {
    if (info.login_pending || info.cli_status === 'checking' || pendingLogins.has(info.runner)) {
      void updateNativeLogin(info.runner, 'status', false);
    }
  }
  if (!pollingAccounts && (state.accounts.some((a) => a.status === 'logging_in') ||
      state.clients.some((c) => c.agent_id && c.login_status === 'logging_in'))) void pollAccountStatus();
}

async function pollAccountStatus() {
  pollingAccounts = true;
  const pending = state.accounts.filter((a) => a.status === 'logging_in');
  const local = state.clients.filter((c) => c.agent_id && c.login_status === 'logging_in');
  try {
    const { accounts, clients } = await api.listAccounts();
    if (Array.isArray(clients)) state.clients = clients;
    const finished = [];
    let inputChanged = false;
    state.accounts = state.accounts.map((account) => {
      if (!pending.includes(account)) return account;
      const updated = accounts.find((a) => a.id === account.id) || account;
      if (updated.status !== 'logging_in') finished.push(updated);
      if (updated.login_input?.attempt_id !== account.login_input?.attempt_id ||
          updated.login_input?.status !== account.login_input?.status) inputChanged = true;
      return updated;
    });
    const changed = local.filter((old) => {
      const current = clients?.find(c => c.agent_id === old.agent_id);
      return current && (current.login_status !== old.login_status || current.login_url !== old.login_url ||
          current.login_input?.attempt_id !== old.login_input?.attempt_id || current.login_input?.status !== old.login_input?.status);
    });
    if (inputChanged && !finished.length && !changed.length) {
      if (state.view === 'hub') renderHub();
      $('ag-form')?.dispatchEvent(new Event('catalogchange'));
      hooks.onRenderAll();
    }
    if (finished.length || changed.length) {
      if (finished.length && state.view === 'hub') toast(finished.map(accountStatusText).join(' · '));
      if (finished.length) await Promise.all([refreshSourcesData(), loadAgentModels()]);
      else await loadAgentModels(changed.map(c => c.agent_id));
      renderRunnerDots();
      hooks.onCatalogChanged();
      if (state.view === 'hub') renderHub();
      const completed = changed.filter(c => state.clients.find(item => item.agent_id === c.agent_id)?.login_status !== 'logging_in');
      if (completed.length) toast(completed.map((c) => {
        const cat = state.modelsByAgent.get(c.agent_id);
        return `${c.client_name} · ${localIssue(cat) || LOGIN_LABELS[cat?.login_status] || '已更新'}`;
      }).join(' · '));
    }
  } catch {
    // The next visible polling tick rechecks any accounts still waiting for OAuth.
  } finally {
    pollingAccounts = false;
  }
}

function accountStatusText(account) {
  if (account.status === 'logging_in') return '登录请求已提交，工作台会自动更新授权结果。';
  return [account.label, LOGIN_LABELS[account.status] || account.status, account.detail].filter(Boolean).join(' · ');
}

export async function readCodexQuota(id, force = false) {
  const previous = codexQuotas.get(id);
  if (previous?.loading || (!force && previous && Date.now() - previous.checked < 60000)) return;
  const entry = { loading: true };
  codexQuotas.set(id, entry);
  try {
    entry.result = await api.accountQuota(id);
  } catch (err) {
    entry.result = { detail: err.message };
  } finally {
    entry.loading = false;
    entry.checked = Date.now();
    if (codexQuotas.get(id) === entry && state.view === 'hub' && state.hubTab === 'accounts') renderHub();
    else if (state.view !== 'hub' && state.inspectorTab === 'project') hooks.onRenderAll();
  }
}

export function codexQuotaHtml(id) {
  const quota = codexQuotas.get(id);
  if (!quota) return '';
  const lines = (quota.result?.windows || []).map((w) => {
    const mins = w.minutes;
    let label = '额度';
    if (mins === 10080) label = '周额度';
    else if (mins > 0) label = (mins % 60 === 0 ? mins / 60 + ' 小时' : mins + ' 分钟') + '额度';
    const group = w.limit_id && w.limit_id !== 'codex' ? w.limit_id + ' · ' : '';
    const reset = w.resets_at ? ' · ' + new Date(w.resets_at * 1000).toLocaleString(undefined, {
      month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    }) + ' 重置' : '';
    return group + label + '剩余 ' + w.remaining_percent + '%' + reset;
  });
  const detail = quota.loading ? '正在读取 Codex 账号额度…' : quota.result?.detail;
  return '<div class="kv-box"><div class="field-head"><span class="kv-label">Codex 账号额度</span>' +
    '<button type="button" class="link-btn" data-quota-refresh="' + escapeHtml(id) + '" ' + (quota.loading ? 'disabled' : '') + '>刷新额度</button></div>' +
    (lines.length ? lines : [detail]).map((s) => '<div class="kv-val">' + escapeHtml(s || '') + '</div>').join('') + '</div>';
}

export function openGeminiKeyModal() {
  if (!DIRECT_API_IMPORT) return;
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">配置 Gemini API Key</h2>
        <p class="modal-sub">验证后保存到本机 Gemini CLI，供所有项目复用。</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="gk-form" class="modal-body" autocomplete="off">
      <div id="gk-err" class="form-error" hidden></div>
      <div class="field-group">
        <label class="ins-label" for="gk-input">Gemini API Key</label>
        <input id="gk-input" class="input mono" type="password" required maxlength="512" placeholder="AIza..." />
      </div>
      <a href="https://aistudio.google.com/apikey" target="_blank" rel="noopener noreferrer" class="link-btn">在 Google AI Studio 获取 API Key ↗</a>
    </form>
    <div class="modal-foot">
      <span></span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="gk-form" class="btn btn-primary" id="gk-submit">验证并保存</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      dialog.querySelector('#gk-form').onsubmit = async (e) => {
        e.preventDefault();
        const btn = dialog.querySelector('#gk-submit');
        const errBox = dialog.querySelector('#gk-err');
        const key = dialog.querySelector('#gk-input').value.trim();
        btn.disabled = true;
        btn.textContent = '验证中…';
        errBox.hidden = true;
        try {
          const result = await api.setGeminiKey(key);
          state.runners = state.runners.map((r) => (r.runner === 'gemini' ? { ...r, ...result } : r));
          await Promise.all([refreshSourcesData(), loadAgentModels(['gemini'])]);
          closeModal();
          renderRunnerDots();
          if (state.view === 'hub') renderHub();
          hooks.onCatalogChanged();
          toast('Gemini API Key 已验证并启用');
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
          btn.textContent = '验证并保存';
        }
      };
    },
  );
}

// ==================== DISCOVER LOCAL AGENTS ====================
export async function runDiscover(showToast = true) {
  state.discovering = true;
  discoverErrors.clear();
  $('btn-hub-discover').disabled = true;
  if (state.view === 'hub') renderHub();
  try {
    const res = await api.discoverAgents({
      project_id: state.activeProjectId || undefined,
      directory: (state.discoverDirectory || '').trim() || undefined,
    });
    state.agents = res.agents || state.agents;
    state.runners = res.runners || state.runners;
    state.discoveredProfiles = res.profiles || res.candidates || [];
    await Promise.all([refreshSourcesData(), loadAgentModels()]);
    renderRunnerDots();
    hooks.onCatalogChanged();
    if (showToast) toast(`扫描完成：发现 ${state.discoveredProfiles.length} 项本地配置/CLI`);
  } catch (err) {
    toast('扫描失败：' + err.message);
  } finally {
    state.discovering = false;
    $('btn-hub-discover').disabled = false;
    if (state.view === 'hub') renderHub();
  }
}

// ==================== HUB VIEW RENDERING ====================
export function renderHub() {
  const body = $('hub-body');
  if (!body || state.hubTab === 'downloads') return;
  if (state.hubTab === 'accounts') renderHubAccounts(body);
  else if (state.hubTab === 'providers' && DIRECT_API_IMPORT) renderHubProviders(body);
  else if (state.hubTab === 'agents') renderHubAgents(body);
  else if (state.hubTab === 'library') renderLibraryHubTab(body);
  else renderHubDiscover(body);
}

export function localLoginControls(catalog) {
  const aid = catalog.login_agent_id;
  const client = aid && state.clients.find(c => c.agent_id === aid);
  const resume = resumeLoginButton(client) || resumeLoginButton(catalog);
  if (resume) return resume;
  if (catalog.source === 'dsh' || (catalog.source === 'pi' && !DIRECT_API_IMPORT)) return '';
  if (aid && catalog.source === 'pi') {
    return `<button type="button" class="btn btn-secondary btn-xs" data-import-api="${escapeHtml(aid)}">导入 API</button>
      <button type="button" class="btn btn-ghost btn-xs" data-select-api="${escapeHtml(aid)}">选择 API</button>`;
  }
  if (!aid || catalog.auth_methods?.length === 0 || catalog.login_status === 'not_required') return '';
  const methods = catalog.auth_methods || [];
  const pending = catalog.login_status === 'logging_in';
  const signedIn = catalog.login_status === 'logged_in' || catalog.workbuddy_auth?.account_status === 'logged_in';
  const selected = selectedLoginMethods.get(aid);
  const loginUrl = loginLink(catalog.login_url || client?.login_url);
  const link = pending && loginUrl;
  const actions = pending ? `<button type="button" class="btn btn-ghost btn-xs" data-cancel-login="${escapeHtml(aid)}">取消等待</button>` : '';
  if (link) {
    return `<a class="btn btn-primary btn-xs" data-auth-link="${escapeHtml(aid)}" href="${escapeHtml(loginUrl)}" target="_blank" rel="noopener noreferrer">打开授权页</a>
      <button type="button" class="btn btn-secondary btn-xs" data-local-check="${escapeHtml(aid)}">已授权，重新检测</button>${actions}
      <span class="card-actor-role">完成授权后切回工作台，会重新检测登录状态。</span>`;
  }
  return `<span data-local-auth="${escapeHtml(aid)}">
    <select class="select" aria-label="登录方式" ${methods.length > 1 ? '' : 'hidden'} ${pending ? 'disabled' : ''}>
      ${methods.length > 1 ? '<option value="">选择登录方式</option>' : ''}
      ${methods.map((m) => `<option value="${escapeHtml(m.id)}"${m.id === selected ? ' selected' : ''}>${escapeHtml(m.name)}</option>`).join('')}
    </select>
    <button type="button" class="btn btn-secondary btn-xs" data-local-login ${pending ? 'disabled' : ''}>${pending ? '等待授权…' : signedIn ? '重新登录' : '登录'}</button>
    ${pending && methods[0]?.type === 'terminal' && methods.length === 1 ? `<span class="card-actor-role">${escapeHtml(methods[0].name)}</span>` : ''}
  </span>${actions}`;
}

function localIssue(catalog) {
  return catalog?.login_error || catalog?.catalog_error;
}

async function recheckLocalLogin(aid, cancel = false, quiet = false) {
  if (localChecks.has(aid)) return;
  localChecks.add(aid);
  try {
    if (cancel) await api.cancelAgentLogin(aid);
    else await api.checkAgentCli(aid);
    await Promise.all([refreshSourcesData(), loadAgentModels([aid])]);
    renderRunnerDots();
    hooks.onCatalogChanged();
    if (state.view === 'hub') renderHub();
    if (quiet) return;
    const cat = state.modelsByAgent.get(aid);
    if (!cancel && cat?.workbuddy_auth && cat.login_status !== 'logging_in') {
      const rejected = cat.login_status === 'session_rejected' && cat.workbuddy_auth.account_status === 'logged_in';
      toast(rejected ? '账号已登录，上次会话授权被拒。请验证会话并刷新模型。' : LOGIN_LABELS[cat.login_status] || '账号检查已完成');
      return;
    }
    toast(cancel ? '已取消等待' : cat?.login_status === 'logging_in'
      ? '客户端还未确认登录。请完成原生授权后重新检测。' : localIssue(cat) || LOGIN_LABELS[cat?.login_status] || '已更新');
  } catch (err) { if (!quiet) toast(err.message); }
  finally { localChecks.delete(aid); }
}

export function bindLocalControls(root) {
  root.querySelectorAll('[data-resume-login]').forEach(b => {
    b.onclick = () => openNativeLoginDialog({attempt_id:b.dataset.resumeLogin, label:b.dataset.loginLabel});
  });
  root.querySelectorAll('[data-auth-link]').forEach(b => b.onclick = () => awaitingBrowserReturn.add(b.dataset.authLink));
  root.querySelectorAll('[data-local-check]').forEach(b => b.onclick = () => recheckLocalLogin(b.dataset.localCheck));
  root.querySelectorAll('[data-cancel-login]').forEach(b => b.onclick = () => recheckLocalLogin(b.dataset.cancelLogin, true));
  root.querySelectorAll('[data-select-api]').forEach(b => b.onclick = () => openRegisteredAgent(b.dataset.selectApi));
  root.querySelectorAll('[data-import-api]').forEach(b => b.onclick = () => openRegisteredAgent(b.dataset.importApi, { importApi: true }));
  root.querySelectorAll('[data-local-auth]').forEach((box) => {
    const btn = box.querySelector('button'), select = box.querySelector('select');
    select.onchange = () => selectedLoginMethods.set(box.dataset.localAuth, select.value);
    btn.onclick = async () => {
      const aid = box.dataset.localAuth;
      btn.disabled = true;
      try {
        if (!select.options.length) {
          const { methods = [], login_input } = await api.agentLogin(aid);
          if (login_input?.attempt_id) { openNativeLoginDialog(login_input); return; }
          if (!methods.length) { toast('此客户端未提供登录方式'); return; }
          select.replaceChildren(...methods.map((m) => new Option(m.name, m.id)));
          select.hidden = methods.length === 1;
          if (methods.length > 1) {
            select.prepend(new Option('选择登录方式', '', true, true));
            select.focus();
            return;
          }
        }
        if (!select.value) { select.focus(); toast('请选择登录方式'); return; }
        const result = await api.agentLogin(aid, true, select.value);
        const client = state.clients.find(c => c.agent_id === aid);
        if (client && result.login) Object.assign(client, {login_status:result.login, login_url:result.login_url, login_input:result.login_input});
        openNativeLoginDialog(result.login_input);
        await Promise.all([refreshSourcesData(), loadAgentModels([aid])]);
        hooks.onCatalogChanged();
        if (state.view === 'hub') renderHub();
        const cat = state.modelsByAgent.get(aid);
        toast(cat?.login_status === 'logging_in' ? '等待客户端授权' : localIssue(cat) || result.detail || LOGIN_LABELS[cat?.login_status || result.login] || '已更新');
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; }
    };
  });
  root.querySelectorAll('[data-local-models]').forEach((btn) => {
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        const aid = btn.dataset.localModels;
        const catalog = normalizeModelsResponse(await api.refreshAgentModels(aid));
        state.modelsByAgent.set(aid, catalog);
        await refreshSourcesData();
        hooks.onCatalogChanged();
        if (state.view === 'hub') renderHub();
        toast([LOGIN_LABELS[catalog.login_status], localIssue(catalog) || `已读取 ${catalog.models.length} 个模型`].filter(Boolean).join(' · '));
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; }
    };
  });
}

export function localRefreshButton(aid, catalog) {
  if (catalog?.workbuddy_auth) {
    if (catalog.login_status === 'logging_in') return '';
    return `<button type="button" class="btn btn-ghost btn-xs" data-local-check="${escapeHtml(aid)}">检查账号</button>
      <button type="button" class="btn btn-ghost btn-xs" data-local-models="${escapeHtml(aid)}">验证会话并刷新模型</button>`;
  }
  const label = state.agents.find(a => a.id === aid)?.source_kind === 'acp' ? '检查状态 / 刷新模型' : '刷新模型';
  return `<button type="button" class="btn btn-ghost btn-xs" data-local-models="${escapeHtml(aid)}">${label}</button>`;
}

function loginBadge(status = 'unknown') {
  const cls = ['logged_in', 'configured', 'available', 'not_required'].includes(status) ? 'ready'
    : ['needs_login', 'blocked', 'quota_exhausted', 'session_rejected'].includes(status) ? 'err' : 'warn';
  return `<span class="sync-badge ${cls}">${escapeHtml(LOGIN_LABELS[status] || status)}</span>`;
}

function workbuddyChecks(auth) {
  if (!auth) return '';
  const time = seconds => {
    if (!Number.isFinite(seconds)) return '';
    const date = new Date(seconds * 1000);
    return Number.isFinite(date.getTime()) ? ' · ' + date.toLocaleString('zh-CN', {hour12:false}) : '';
  };
  const session = {verified:'已通过', rejected:'被拒绝'}[auth.session_status] || '尚未验证';
  return `<div class="card-actor-role">账号检查 · ${escapeHtml(LOGIN_LABELS[auth.account_status] || '待确认')}${time(auth.checked_at)}</div>
    <div class="card-actor-role">上次会话验证 · ${escapeHtml(session)}${time(auth.session_checked_at)}</div>`;
}

function accountModelList(models = [], clientName = '', cached = false) {
  if (!models.length) return '';
  const routesOnly = models.every(m => m.name?.startsWith('自动路由 · ')) ||
    (/workbuddy|codebuddy/i.test(clientName) && models.every(m => !m.provider && /^(fast|balanced|primary|deep)$/i.test(m.name || m.id)));
  return `<details class="model-catalog"><summary>${cached ? '上次模型目录' : routesOnly ? '自动路由' : '可用模型'}（${models.length}）</summary>
    ${routesOnly ? '<div class="card-actor-role">客户端仅返回这些选项，未提供具体厂商和模型。</div>' : ''}
    <ul>${models.map(m => `<li><span title="${escapeHtml(m.id)}">${escapeHtml(m.name || m.id)}</span>
      <span>${escapeHtml((m.efforts || []).filter(level => level !== 'auto').map(level => EFFORT_LABELS[level] || level).join(' / '))}</span></li>`).join('')}</ul></details>`;
}

function renderHubAccounts(body) {
  const accountGroups = new Map();
  const clients = new Map();
  for (const group of state.clients) {
    if (group.agent_id) clients.set(group.agent_id, group);
    else for (const id of group.account_ids || []) accountGroups.set(id, group);
  }
  // Older services listed these Agents in the registry but omitted their account groups.
  for (const agent of state.agents) {
    if (clients.has(agent.id)) continue;
    const catalog = state.modelsByAgent.get(agent.id);
    if (catalog?.login_agent_id || agent.source_kind === 'acp' ||
        (agent.source_kind === 'custom_cli' && ['pi', 'opencode', 'dsh'].includes(agent.source_config?.adapter))) {
      clients.set(agent.id, {
        agent_id: agent.id, client_name: agent.name, login_status: catalog?.login_status || 'unknown',
        legacy: !catalog?.login_agent_id,
      });
    }
  }

  const localCards = [...clients.values()].map(group => {
    const aid = group.agent_id;
    const agent = state.agents.find(a => a.id === aid);
    const cat = { source: group.source || agent?.source_config?.adapter, ...state.modelsByAgent.get(aid),
      login_agent_id: aid, login_status: group.login_status };
    if (group.workbuddy_auth) cat.workbuddy_auth = group.workbuddy_auth;
    const manual = group.can_refresh_models === false || (cat.source === 'manual' && !group.login_url && !cat.auth_methods);
    const provider = state.providers.find(p => p.id === cat.provider_id);
    return `<div class="hub-card"><div class="card-head"><div class="card-actor">
      ${actorBadgeHtml({id:aid,agent_id:aid,display_tag:group.client_name})}
      <strong>${escapeHtml(agent ? agentLabel(agent, group.client_name) : group.client_name)}</strong></div>${loginBadge(cat.login_status)}</div>
      ${cat.source === 'pi' ? `<div class="card-actor-role">${escapeHtml(provider?.name || cat.provider_name || 'Pi 本机配置')}</div>` : ''}
      ${cat.source === 'dsh' ? '<div class="card-actor-role">使用该客户端的本机模型配置。更换提供方后请刷新模型。</div>' : ''}
      ${manual ? '<div class="card-actor-role">在客户端配置账号，在 Agent 中填写模型 ID。</div>' : ''}
      ${group.legacy ? '<div class="card-actor-role">重启工作台后可使用此客户端的登录接口。</div>' : ''}
      ${workbuddyChecks(cat.workbuddy_auth)}
      <div class="seat-action-bar">${group.legacy || manual ? resumeLoginButton(group) || resumeLoginButton(cat) : localLoginControls(cat) + localRefreshButton(aid, cat)}
        <button type="button" class="btn btn-ghost btn-xs" data-local-edit="${escapeHtml(aid)}">配置 Agent</button></div>
      ${localIssue(cat) && cat.login_status !== 'logging_in' ? `<div class="form-error">${escapeHtml(localIssue(cat))}</div>` : ''}
      ${accountModelList(cat.models, group.client_name, cat.workbuddy_auth && (group.catalog_stale || cat.login_status !== 'logged_in'))}</div>`;
  });
  const accounts = state.accounts.filter(acc => acc.id === (acc.login_account_id || acc.id));
  const accountCards = accounts.map(acc => {
    const id = acc.id;
    const group = accountGroups.get(id) || { client_id: acc.client_id || acc.runner, client_name: acc.client_name || acc.runner };
    const status = acc.status || 'unknown';
    if (acc.runner === 'gpt') {
      if (status !== 'logged_in') codexQuotas.delete(id);
      else if (state.view === 'hub') void readCodexQuota(id);
    }
    const pending = status === 'logging_in';
    const ready = ['logged_in', 'configured', 'quota_exhausted'].includes(status);
    const methods = pending ? [] : acc.login_methods || [];
    const badge = {antigravity:'gemini', codex:'gpt'}[group.client_id] || group.client_id;
    const title = acc.label && acc.label !== group.client_name ? group.client_name + ' · ' + acc.label : group.client_name;
    return `<div class="hub-card"><div class="card-head"><div class="card-actor">
      ${actorBadgeHtml(badge)}<strong title="${escapeHtml(acc.config_dir || id)}">${escapeHtml(title)}</strong></div>
      ${acc.catalog_pending && status === 'unknown' ? '<span class="sync-badge warn">检查中</span>' : loginBadge(status)}</div>
      <div class="seat-action-bar">
        ${resumeLoginButton(acc) || `<button type="button" class="btn ${ready ? 'btn-secondary' : 'btn-primary'} btn-xs" data-acc-login="${escapeHtml(id)}" ${pending ? 'disabled' : ''}>${pending ? '等待授权…' : ready ? '重新登录' : '登录'}</button>
        <button type="button" class="btn btn-ghost btn-xs" data-acc-check="${escapeHtml(id)}" ${pending ? 'disabled' : ''}>检查状态 / 刷新模型</button>`}
        ${methods.map(method => `<button type="button" class="btn btn-secondary btn-xs" data-acc-login="${escapeHtml(id)}" data-login-method="${escapeHtml(method.id)}">${escapeHtml(method.name || method.id)}</button>`).join('')}
        ${DIRECT_API_IMPORT && group.client_id === 'gemini' && id === 'gemini-cli' ? '<button type="button" class="btn btn-ghost btn-xs" data-gemini-key>配置 API Key</button>' : ''}
      </div>
      <div class="seat-action-bar">${(acc.agent_ids || state.agents.filter(a => a.login_account_id === id).map(a => a.id)).map(aid => {
        const a = state.agents.find(a => a.id === aid);
        return a ? `<button type="button" class="btn btn-ghost btn-xs" data-local-edit="${escapeHtml(aid)}">配置 ${escapeHtml(agentLabel(a, group.client_name))}</button>` : '';
      }).join('')}</div>
      ${acc.catalog_stale ? '<div class="card-actor-role">上次的模型目录</div>' : ''}
      ${acc.detail ? `<div class="card-actor-role">${escapeHtml(acc.detail)}</div>` : ''}
      ${acc.runner === 'gpt' && status === 'logged_in' ? codexQuotaHtml(id) : ''}
      ${accountModelList(normalizeModelsResponse({models:acc.models || {}}).models)}</div>`;
  });

  body.innerHTML = `<div class="hub-wrap"><section>
    <div class="hub-sec-head"><h2>客户端账号</h2>
      <button type="button" class="btn btn-secondary btn-xs" id="btn-add-account">＋ 添加隔离账号</button></div>
    <div class="grid-2">${[...localCards, ...accountCards].join('') || '<div class="hub-card">暂无客户端账号</div>'}</div>
  </section></div>`;

  body.querySelectorAll('[data-gemini-key]').forEach((b) => {
    b.onclick = () => openGeminiKeyModal();
  });
  bindLocalControls(body);
  body.querySelectorAll('[data-local-edit]').forEach((b) => b.onclick = () => openRegisteredAgent(b.dataset.localEdit));
  body.querySelector('#btn-add-account')?.addEventListener('click', () => openAccountModal());
  body.querySelectorAll('[data-quota-refresh]').forEach((b) => {
    b.onclick = () => {
      void readCodexQuota(b.dataset.quotaRefresh, true);
      renderHub();
    };
  });

  const runAccountOp = async (btn, accId, isLogin) => {
    btn.disabled = true;
    const prevText = btn.textContent;
    btn.textContent = isLogin ? '启动登录…' : '刷新中…';
    try {
      const res = isLogin ? await api.accountLogin(accId, btn.dataset.loginMethod) : await api.accountCheck(accId);
      if (isLogin) openNativeLoginDialog(res.login_input);
      codexQuotas.delete(res.id || accId);
      await Promise.all([refreshSourcesData(), loadAgentModels()]);
      renderRunnerDots();
      renderHub();
      hooks.onCatalogChanged();
      const updated = state.accounts.find((a) => a.id === (res.id || accId)) || res;
      toast(
        isLogin
          ? accountStatusText(updated)
          : `${updated.label || updated.id} · ${LOGIN_LABELS[updated.status] || updated.status}${
              updated.detail ? ' · ' + updated.detail : ''
            }`,
      );
    } catch (err) {
      await Promise.all([refreshSourcesData(), loadAgentModels()]).catch(() => {});
      renderRunnerDots();
      renderHub();
      hooks.onCatalogChanged();
      toast(err.message);
      btn.disabled = false;
      btn.textContent = prevText;
    }
  };

  body.querySelectorAll('[data-acc-login]').forEach((b) => {
    b.onclick = () => void runAccountOp(b, b.dataset.accLogin, true);
  });
  body.querySelectorAll('[data-acc-check]').forEach((b) => {
    b.onclick = () => void runAccountOp(b, b.dataset.accCheck, false);
  });
}

function renderHubProviders(body) {
  const cards = state.providers.length
    ? state.providers
        .map((p) => {
          const models = p.models && typeof p.models === 'object' ? Object.keys(p.models) : [];
          return `
            <div class="hub-card">
              <div class="card-head">
                <div>
                  <div class="card-actor-name">${escapeHtml(p.name)} <span class="pill" style="margin-left:5px">${escapeHtml(
                    PROTOCOL_LABELS[p.protocol] || p.protocol,
                  )}</span></div>
                  <div class="card-actor-role mono" style="margin-top:2px">${escapeHtml(p.base_url)}</div>
                </div>
                <span class="sync-badge ${p.enabled ? 'ready' : 'warn'}">${p.enabled ? '已启用' : '已停用'}</span>
              </div>
              <div class="kv-grid">
                <div class="kv-box">
                  <div class="kv-label">凭据引用</div>
                  <div class="kv-val">${escapeHtml(p.secret_ref || '无鉴权（如本地 Ollama）')}</div>
                </div>
                <div class="kv-box">
                  <div class="kv-label">已探测模型</div>
                  <div class="kv-val">${models.length} 个模型</div>
                </div>
              </div>
              ${
                models.length
                  ? `<details class="model-catalog">
                      <summary>查看可用模型（${models.length}）</summary>
                      <ul>${models.slice(0, 60).map((m) => `<li><span class="mono">${escapeHtml(m)}</span></li>`).join('')}</ul>
                    </details>`
                  : ''
              }
              <div class="seat-action-bar">
                <button type="button" class="btn btn-primary btn-xs" data-test-prov="${escapeHtml(p.id)}">测试连通 & 拉取模型</button>
                <button type="button" class="btn btn-secondary btn-xs" data-agent-from-prov="${escapeHtml(p.id)}">基于此建 Agent</button>
                <button type="button" class="btn btn-ghost btn-xs" data-edit-prov="${escapeHtml(p.id)}">编辑</button>
                <button type="button" class="btn btn-danger btn-xs" data-del-prov="${escapeHtml(p.id)}">删除</button>
              </div>
            </div>
          `;
        })
        .join('')
    : `<div class="hub-card" style="grid-column:1/-1;text-align:center;padding:28px">
        <div style="font-weight:600;margin-bottom:6px">尚未登记 API 提供方</div>
        <div class="card-actor-role" style="margin-bottom:12px">支持 OpenAI 兼容（DeepSeek / OpenRouter / vLLM / OneAPI）、Anthropic Messages、Gemini API、本地 Ollama 与 Webhook。</div>
        <div><button type="button" class="btn btn-primary btn-sm" id="btn-empty-add-prov">＋ 添加第一个 API 提供方</button></div>
      </div>`;

  body.innerHTML = `
    <div class="hub-wrap">
      <section>
        <div class="hub-sec-head">
          <h2>API 与网关提供方（${state.providers.length}）</h2>
          <span style="font-size:11.5px;color:var(--text-muted)">API Key 存系统凭据库或环境变量引用，绝不明文落数据库</span>
        </div>
        <div class="grid-2">${cards}</div>
      </section>
    </div>
  `;

  body.querySelector('#btn-empty-add-prov')?.addEventListener('click', () => openProviderModal(null));
  body.querySelectorAll('[data-edit-prov]').forEach((b) => {
    b.onclick = () => openProviderModal(state.providers.find((x) => x.id === b.dataset.editProv));
  });
  body.querySelectorAll('[data-agent-from-prov]').forEach((b) => {
    const prov = state.providers.find((x) => x.id === b.dataset.agentFromProv);
    b.onclick = () =>
      openAgentModal(null, {
        source_kind: prov?.protocol === 'webhook' ? 'webhook' : 'api',
        provider_id: prov?.id,
        name: prov ? `${prov.name} Agent` : '',
      });
  });
  body.querySelectorAll('[data-test-prov]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      b.textContent = '测试中…';
      try {
        const res = await api.testProvider(b.dataset.testProv);
        const count = res.models ? Object.keys(res.models).length : 0;
        await Promise.all([refreshSourcesData(), loadAgentModels()]);
        renderHub();
        toast(`连接成功，拉取到 ${count} 个模型`);
      } catch (err) {
        toast('测试失败：' + err.message);
        renderHub();
      }
    };
  });
  body.querySelectorAll('[data-del-prov]').forEach((b) => {
    b.onclick = async () => {
      try {
        await api.deleteProvider(b.dataset.delProv);
        await refreshSourcesData();
        renderHub();
        toast('已删除提供方');
      } catch (err) {
        toast(err.message);
      }
    };
  });
}

function renderHubAgents(body) {
  const cards = state.agents
    .map((a) => {
      const src = a.source_config || {};
      const prov = src.provider_id ? state.providers.find((p) => p.id === src.provider_id) : null;
      const acc = src.account_id ? state.accounts.find((x) => x.id === src.account_id) : null;
      const catalog = state.modelsByAgent.get(a.id) || { models: [], favorites: {} };
      const loginAccId = catalog.login_account_id || a.login_account_id || null;
      const loginAcc = loginAccId ? state.accounts.find((x) => x.id === loginAccId) : null;
      const loginStatus = loginAcc?.status || catalog.login_status || null;
      const clientName = catalog.client_name || a.client_name || prov?.name || '';
      const params = src.params || {};
      const paramPills = Object.entries(params)
        .filter(([, v]) => v !== undefined && v !== null && v !== '')
        .slice(0, 4)
        .map(([k, v]) => `<span class="pill evidence">${escapeHtml(k)}: ${escapeHtml(typeof v === 'object' ? JSON.stringify(v) : String(v))}</span>`)
        .join('');
      const favCount = Object.keys(catalog.favorites || {}).length;
      const caps = state.capsByAgent.get(a.id);
      const imgMeta = caps?.image_input ? IMAGE_CAP_LABELS[caps.image_input] || [`识图：${caps.image_input}`, ''] : null;

      return `
        <div class="hub-card">
          <div class="card-head">
            <div class="card-actor">
              ${actorBadgeHtml({id:a.id, agent_id:a.id, display_tag:a.name}, 'sm')}
              <div>
                <div class="card-actor-name">${escapeHtml(agentLabel(a, clientName))}</div>
                <div class="card-actor-role">
                  ${escapeHtml(SOURCE_KIND_LABELS[a.source_kind] || a.source_kind || 'cli')}
                  ${a.core ? ' · 核心' : ''}
                  ${prov && catalog.source === 'pi' ? ` · ${escapeHtml(prov.name)}` : ''}
                  ${acc ? ` · 账号: ${escapeHtml(acc.label || acc.id)}` : ''}
                  ${src.borrow_runner ? ` · 借壳 ${escapeHtml(BRAND[src.borrow_runner]?.name || src.borrow_runner)}` : ''}
                </div>
              </div>
            </div>
            <div style="display:flex;gap:4px">
              <button type="button" class="btn btn-ghost btn-xs" data-fav-agent="${escapeHtml(a.id)}" title="收藏模型与设置别名">★${favCount ? ' ' + favCount : ''}</button>
              <button type="button" class="btn btn-secondary btn-xs" data-edit-agent="${escapeHtml(a.id)}">编辑</button>
            </div>
          </div>
          <div style="display:flex;gap:5px;flex-wrap:wrap">
            <span class="pill evidence">模型：${escapeHtml(a.model || '运行器默认')}</span>
            <span class="pill evidence">强度：${escapeHtml(EFFORT_LABELS[a.effort] || a.effort || '自动')}</span>
            <span class="pill">${loginAcc?.catalog_stale || catalog.catalog_error ? '上次目录' : '目录'}：${catalog.models.length} 项</span>
            ${loginStatus ? loginBadge(loginStatus) : ''}
            ${imgMeta ? `<span class="sync-badge ${imgMeta[1]}">${escapeHtml(imgMeta[0])}</span>` : ''}
            ${paramPills}
          </div>
          ${
            !catalog.models.length && !loginAcc?.catalog_pending
              ? `<div class="card-actor-role">${
                  loginAccId
                    ? `模型目录为空：请先登录 ${escapeHtml(clientName || '客户端')} 或点击「刷新模型」`
                    : prov
                      ? `「${escapeHtml(prov.name)}」尚未返回模型，请刷新模型或手动填写模型 ID`
                      : catalog.can_refresh_models ? '可从此客户端读取模型目录' : '当前来源支持在编辑框手动指定模型 ID'
                }</div>`
              : ''
          }
          <div class="seat-action-bar">
            ${
              loginAccId
                ? resumeLoginButton(loginAcc) || resumeLoginButton(catalog) || `<button type="button" class="btn ${
                    loginStatus === 'logged_in' || loginStatus === 'configured' ? 'btn-secondary' : 'btn-primary'
                  } btn-xs" data-agent-login="${escapeHtml(a.id)}" ${loginStatus === 'logging_in' ? 'disabled' : ''}>${
                    loginStatus === 'logging_in'
                      ? '等待授权…'
                      : loginStatus === 'logged_in' || loginStatus === 'configured'
                        ? `重登 ${escapeHtml(clientName || '客户端')}`
                        : `登录 ${escapeHtml(clientName || '客户端')}`
                  }</button>
                  <button type="button" class="btn btn-ghost btn-xs" data-agent-check="${escapeHtml(a.id)}" ${
                    loginStatus === 'logging_in' ? 'disabled' : ''
                  }>检查状态 / 刷新模型</button>`
                : (catalog.can_refresh_models || catalog.login_input) ? localLoginControls(catalog) + localRefreshButton(a.id, catalog) : prov && DIRECT_API_IMPORT
                  ? `<button type="button" class="btn btn-ghost btn-xs" data-edit-agent-prov="${escapeHtml(prov.id)}">配置提供方（${escapeHtml(
                      prov.name,
                    )}）</button>`
                  : `<button type="button" class="btn btn-ghost btn-xs" data-edit-agent="${escapeHtml(a.id)}">配置来源</button>`
            }
          </div>
          ${localIssue(catalog) && loginStatus !== 'logging_in' ? `<div class="form-error">${escapeHtml(localIssue(catalog))}</div>` : ''}
          ${accountModelList(catalog.models, clientName, catalog.workbuddy_auth && loginStatus !== 'logged_in')}
          <div style="font-size:12px;color:var(--text-secondary);line-height:1.5">${
            a.role_prompt
              ? escapeHtml(a.role_prompt.slice(0, 180)) + (a.role_prompt.length > 180 ? '…' : '')
              : '<span style="color:var(--text-muted)">未设置全局角色卡</span>'
          }</div>
          ${src.discovered_from ? `<div class="mono" style="font-size:10.5px;color:var(--text-muted)">来源：${escapeHtml(src.discovered_from)}${src.follow_source ? '（动态跟随）' : ''}</div>` : ''}
        </div>
      `;
    })
    .join('');

  body.innerHTML = `
    <div class="hub-wrap">
      <section>
        <div class="hub-sec-head">
          <h2>已注册 Agent（${state.agents.length}）</h2>
          <span style="font-size:11.5px;color:var(--text-muted)">任意 Agent 都可加入群聊成为讨论席位，支持按客户端/账号独立登录与刷新模型</span>
        </div>
        <div class="grid-2">${cards}</div>
      </section>
    </div>
  `;

  body.querySelectorAll('[data-edit-agent]').forEach((b) => {
    b.onclick = () => void openRegisteredAgent(b.dataset.editAgent);
  });
  bindLocalControls(body);
  body.querySelectorAll('[data-edit-agent-prov]').forEach((b) => {
    b.onclick = () => openProviderModal(state.providers.find((x) => x.id === b.dataset.editAgentProv));
  });
  body.querySelectorAll('[data-fav-agent]').forEach((b) => {
    b.onclick = () => openFavoritesModal(state.agents.find((x) => x.id === b.dataset.favAgent));
  });
  const runAgentAuth = async (btn, aid, isLogin) => {
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = isLogin ? '启动登录…' : '刷新中…';
    try {
      const res = isLogin ? await api.agentLogin(aid, true) : await api.checkAgentCli(aid);
      if (isLogin) openNativeLoginDialog(res.login_input);
      await Promise.all([refreshSourcesData(), loadAgentModels([aid])]);
      renderRunnerDots();
      renderHub();
      hooks.onCatalogChanged();
      const statusTxt = LOGIN_LABELS[res.login || res.status] || res.login || res.status || '已更新';
      toast(res.login_pending ? '请在浏览器中完成授权，状态将自动刷新' : `${statusTxt}${res.detail || res.cli_detail ? ' · ' + (res.detail || res.cli_detail) : ''}`);
    } catch (err) {
      await Promise.all([refreshSourcesData(), loadAgentModels([aid])]).catch(() => {});
      renderRunnerDots();
      renderHub();
      hooks.onCatalogChanged();
      toast(err.message);
      btn.disabled = false;
      btn.textContent = prev;
    }
  };
  body.querySelectorAll('[data-agent-login]').forEach((b) => {
    b.onclick = () => void runAgentAuth(b, b.dataset.agentLogin, true);
  });
  body.querySelectorAll('[data-agent-check]').forEach((b) => {
    b.onclick = () => void runAgentAuth(b, b.dataset.agentCheck, false);
  });
}

function formatCandidateCaps(caps) {
  if (!caps || typeof caps !== 'object') return '';
  const pills = [];
  if (caps.chat === 'protocol_ready') pills.push('<span class="sync-badge ready">对话：协议就绪</span>');
  else if (caps.chat) pills.push(`<span class="pill">对话：${escapeHtml(caps.chat)}</span>`);
  if (caps.image === 'declared') pills.push('<span class="sync-badge ready">识图：已声明</span>');
  else if (caps.image === 'unsupported') pills.push('<span class="pill">识图：不支持</span>');
  else if (caps.image) pills.push(`<span class="pill">识图：${escapeHtml(caps.image)}</span>`);
  if (caps.write === 'unknown') pills.push('<span class="sync-badge warn">写入：尚无证据</span>');
  else if (caps.write) pills.push(`<span class="pill">写入：${escapeHtml(caps.write)}</span>`);
  return pills.join('');
}

function renderHubDiscover(body) {
  let content;
  if (state.discovering) {
    content = `<div class="candidate-row" style="color:var(--text-muted)">正在扫描本机 CLI、桌面软件、ACP 工具、Claude/Gemini 自定义 agent、Codex profile 及项目内配置…</div>`;
  } else if (state.discoveredProfiles === null) {
    content = `<div class="candidate-row" style="color:var(--text-muted)">点击「扫描」发现本地 Agent（可指定自定义安装目录）。</div>`;
  } else if (!state.discoveredProfiles.length) {
    content = `<div class="candidate-row" style="color:var(--text-muted)">未发现额外本地 Agent 定义（可检查 ~/.claude/agents/*.md、~/.codex/config.toml、项目 .claude/agents/ 或指定安装目录）。</div>`;
  } else {
    content = state.discoveredProfiles
      .map((item, idx) => {
        const isDesktop = item.kind === 'desktop';
        const isAcp = item.kind === 'acp';
        const isProvider = item.kind === 'provider';
        const missingRuntime = isAcp && item.status === 'missing_runtime';
        const acpVerified = isAcp && (item.status === 'verified' || item.runnable === true);
        const importable = ['agent', 'cli', 'profile', 'extension'].includes(item.kind) || acpVerified;
        const capHtml = formatCandidateCaps(item.capabilities);
        const rowErr = item.candidate_id ? discoverErrors.get(item.candidate_id) : '';
        const kindBadge = isProvider ? 'Codex 模型提供方' : item.kind === 'installed_cli' ? '本地 CLI' : item.kind;
        const statusBadge = isDesktop
          ? `<span class="sync-badge ready">已安装</span>`
          : isProvider
            ? item.active
              ? `<span class="sync-badge ready">当前默认</span>`
              : ''
            : missingRuntime
              ? `<span class="sync-badge warn">缺少 Node.js</span>`
              : isAcp
                ? `<span class="sync-badge ${acpVerified ? 'ready' : 'warn'}">${acpVerified ? '已验证 ACP' : '未验证 ACP'}</span>`
                : '';

        let actionHtml = `<span class="card-actor-role">${
          isDesktop
            ? '桌面应用'
            : isProvider
              ? 'Codex 配置来源'
              : missingRuntime
                ? '缺少运行环境'
                : item.status === 'incomplete' ? '安装不完整' : item.kind === 'installed_cli' ? '尚未适配' : '参考来源'
        }</span>`;
        if (item.agent_id) {
          actionHtml = `<button type="button" class="btn btn-secondary btn-xs" data-config-agent="${escapeHtml(item.agent_id)}">配置 Agent</button>`;
        } else if (isDesktop && item.acp_candidate_id && item.candidate_id) {
          actionHtml = `<div style="display:flex;align-items:center;gap:8px;flex-shrink:0">
            <button type="button" class="btn btn-primary btn-xs" data-verify-import-idx="${idx}">验证并导入</button>
          </div>`;
        } else if (isAcp && !acpVerified && !missingRuntime && item.candidate_id) {
          actionHtml = `<div style="display:flex;align-items:center;gap:8px;flex-shrink:0">
            <button type="button" class="btn btn-primary btn-xs" data-verify-import-idx="${idx}">验证并导入</button>
            <button type="button" class="btn btn-secondary btn-xs" data-verify-idx="${idx}">验证 ACP 握手</button>
          </div>`;
        } else if (importable && item.candidate_id) {
          actionHtml = `<div style="display:flex;align-items:center;gap:8px;flex-shrink:0">
            ${
              item.kind === 'agent' || item.kind === 'profile'
                ? `<label style="display:flex;align-items:center;gap:4px;font-size:11px;color:var(--text-muted);cursor:pointer"><input type="checkbox" data-follow-idx="${idx}" checked />跟随源文件</label>`
                : ''
            }
            <button type="button" class="btn btn-primary btn-xs" data-import-idx="${idx}">一键导入</button>
          </div>`;
        }

        const desc = item.description || item.detail || '';

        return `
          <div class="candidate-row">
            <div class="card-actor" style="min-width:0;flex:1">
              ${actorBadgeHtml({id:item.registered_agent_id || item.runner || item.name, display_tag:item.name}, 'sm')}
              <div style="min-width:0;flex:1">
                <div class="card-actor-name" style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
                  <span>${escapeHtml(item.display_name || item.name)}</span>
                  <span class="pill">${escapeHtml(kindBadge)}</span>
                  ${item.agent_id ? '<span class="sync-badge ready">已导入</span>' : statusBadge}
                  ${item.config_section ? `<span class="pill mono">${escapeHtml(item.config_section)}</span>` : ''}
                  ${item.model ? `<span class="pill evidence">${escapeHtml(item.model)}</span>` : ''}
                  ${item.tools?.length ? `<span class="pill">工具 ${item.tools.length}</span>` : ''}
                </div>
                ${capHtml ? `<div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:4px">${capHtml}</div>` : ''}
                ${desc ? `<div style="font-size:11.5px;color:var(--text-secondary);margin-top:3px">${escapeHtml(desc)}</div>` : ''}
                <div class="card-actor-role mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(
                  item.path || '',
                )}">${escapeHtml(item.path || '')}</div>
                ${rowErr ? `<div class="form-error" style="margin-top:6px;padding:5px 8px;font-size:11.5px">${escapeHtml(rowErr)}</div>` : ''}
              </div>
            </div>
            ${actionHtml}
          </div>
        `;
      })
      .join('');
  }

  body.innerHTML = `
    <div class="hub-wrap">
      <section>
        <div class="hub-sec-head">
          <h2>本机与当前项目中的 Agent</h2>
        </div>
        <div class="hub-card" style="margin-bottom:12px">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input type="text" id="hub-discover-dir" class="input mono" style="flex:1;min-width:220px" value="${escapeHtml(
              state.discoverDirectory || '',
            )}" placeholder="可选：指定本机安装目录（留空则扫描默认路径与当前项目）" />
            <button type="button" class="btn btn-secondary btn-xs" id="btn-hub-discover-pick">选择目录…</button>
            ${state.discoverDirectory ? `<button type="button" class="btn btn-ghost btn-xs" id="btn-hub-discover-clear">清空</button>` : ''}
            <button type="button" class="btn btn-primary btn-xs" id="btn-hub-discover-go" ${state.discovering ? 'disabled' : ''}>${
              state.discovering ? '扫描中…' : '扫描'
            }</button>
          </div>
        </div>
        <div class="candidate-list">${content}</div>
      </section>
    </div>
  `;

  body.querySelectorAll('[data-config-agent]').forEach((b) => {
    b.onclick = () => void openRegisteredAgent(b.dataset.configAgent);
  });
  const dirInput = body.querySelector('#hub-discover-dir');
  dirInput?.addEventListener('input', () => {
    state.discoverDirectory = dirInput.value;
  });
  body.querySelector('#btn-hub-discover-pick')?.addEventListener('click', async () => {
    try {
      const picked = await api.pickFolder('project', state.discoverDirectory || undefined);
      if (picked && !picked.cancelled && picked.path) {
        state.discoverDirectory = picked.path;
        await runDiscover(true);
      }
    } catch (err) {
      toast('选择目录失败：' + err.message);
    }
  });
  body.querySelector('#btn-hub-discover-clear')?.addEventListener('click', () => {
    state.discoverDirectory = '';
    void runDiscover(true);
  });
  body.querySelector('#btn-hub-discover-go')?.addEventListener('click', () => {
    state.discoverDirectory = dirInput?.value.trim() || '';
    void runDiscover(true);
  });

  body.querySelectorAll('[data-verify-import-idx]').forEach((btn) => {
    btn.onclick = async () => {
      const idx = Number(btn.dataset.verifyImportIdx);
      const item = state.discoveredProfiles[idx];
      if (!item?.candidate_id) return;
      btn.disabled = true;
      btn.textContent = '验证并导入中…';
      discoverErrors.delete(item.candidate_id);
      try {
        const created = await api.importAgent({
          candidate_id: item.candidate_id,
          project_id: state.activeProjectId || undefined,
          directory: (state.discoverDirectory || '').trim() || undefined,
          verify: true,
        });
        item.agent_id = created.id;
        for (const peer of state.discoveredProfiles) {
          if (peer.candidate_id === item.acp_candidate_id || peer.acp_candidate_id === item.candidate_id) peer.agent_id = created.id;
        }
        await Promise.all([refreshSourcesData(), loadAgentModels([created.id])]);
        hooks.onCatalogChanged();
        toast(`握手通过并已导入 Agent「${created.name}」`);
        switchHubTab('agents');
      } catch (err) {
        // Keep desktop entry as "已安装" and show returned handshake/import reason inline on the row.
        discoverErrors.set(item.candidate_id, err.message);
        toast('验证导入失败：' + err.message);
        renderHub();
      }
    };
  });

  body.querySelectorAll('[data-verify-idx]').forEach((btn) => {
    btn.onclick = async () => {
      const idx = Number(btn.dataset.verifyIdx);
      const item = state.discoveredProfiles[idx];
      if (!item?.candidate_id) return;
      btn.disabled = true;
      btn.textContent = '握手中…';
      discoverErrors.delete(item.candidate_id);
      try {
        const res = await api.verifyDiscoveredAgent({
          candidate_id: item.candidate_id,
          project_id: state.activeProjectId || undefined,
          directory: (state.discoverDirectory || '').trim() || undefined,
        });
        item.status = res.status || 'verified';
        item.runnable = true;
        if (res.capabilities) item.capabilities = res.capabilities;
        toast(`ACP 握手通过：${item.display_name || item.name}`);
        renderHub();
      } catch (err) {
        discoverErrors.set(item.candidate_id, err.message);
        toast('ACP 验证失败：' + err.message);
        renderHub();
      }
    };
  });

  body.querySelectorAll('[data-import-idx]').forEach((btn) => {
    btn.onclick = async () => {
      const idx = Number(btn.dataset.importIdx);
      const item = state.discoveredProfiles[idx];
      const follow = Boolean(body.querySelector(`[data-follow-idx="${idx}"]`)?.checked);
      btn.disabled = true;
      btn.textContent = '导入中…';
      try {
        const created = await api.importAgent({
          candidate_id: item.candidate_id,
          project_id: state.activeProjectId || undefined,
          directory: (state.discoverDirectory || '').trim() || undefined,
          follow_source: follow,
        });
        await Promise.all([refreshSourcesData(), loadAgentModels([created.id])]);
        hooks.onCatalogChanged();
        item.agent_id = created.id;
        for (const p of state.discoveredProfiles) {
          if (p.acp_candidate_id === item.candidate_id) p.agent_id = created.id;
        }
        toast(`已导入 Agent「${created.name}」，现在可加入任意群聊席位`);
        switchHubTab('agents');
      } catch (err) {
        toast('导入失败：' + err.message);
        btn.disabled = false;
        btn.textContent = '一键导入';
      }
    };
  });
}

// ==================== MODALS: ACCOUNT / PROVIDER / AGENT / FAVORITES ====================
function openAccountModal() {
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">新建隔离账号 Profile</h2>
        <p class="modal-sub">为 Claude / Codex / Gemini 分配独立配置目录，避免覆盖本机全局登录</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="acc-form" class="modal-body">
      <div id="acc-err" class="form-error" hidden></div>
      <div class="field-group">
        <label class="ins-label" for="af-runner">运行器</label>
        <select id="af-runner" class="select">
          ${state.runners.map((r) => `<option value="${escapeHtml(r.runner)}" ${r.runner === 'gpt' ? 'selected' : ''}>${escapeHtml(
            r.runner === 'gemini' ? 'Gemini CLI / Antigravity' : r.client_name || BRAND[r.runner]?.name || r.runner
          )}</option>`).join('')}
        </select>
      </div>
      <div class="field-group" id="af-mode-wrap" hidden>
        <label class="ins-label" for="af-mode">Gemini 认证模式</label>
        <select id="af-mode" class="select">
          <option value="cli">独立目录 Gemini CLI</option>
          <option value="oauth">独立目录 Google OAuth</option>
          <option value="account">Antigravity 本机共享账号</option>
        </select>
      </div>
      <div class="field-group">
        <label class="ins-label" for="af-label">账号备注名</label>
        <input id="af-label" class="input" type="text" required maxlength="80" placeholder="例如：团队 Pro 号 / 个人号" />
      </div>
    </form>
    <div class="modal-foot">
      <span></span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="acc-form" class="btn btn-primary" id="af-submit">创建账号</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const runnerSel = dialog.querySelector('#af-runner');
      const modeWrap = dialog.querySelector('#af-mode-wrap');
      runnerSel.onchange = () => {
        modeWrap.hidden = runnerSel.value !== 'gemini';
      };
      dialog.querySelector('#acc-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#acc-err');
        const btn = dialog.querySelector('#af-submit');
        errBox.hidden = true;
        btn.disabled = true;
        try {
          const runner = runnerSel.value;
          const payload = {
            runner,
            label: dialog.querySelector('#af-label').value.trim(),
            mode: runner === 'gemini' ? dialog.querySelector('#af-mode').value : 'cli',
          };
          await api.createAccount(payload);
          await refreshSourcesData();
          closeModal();
          renderHub();
          toast('隔离账号已创建，点击「发起官方登录」完成授权');
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

const PI_PROTOCOLS = ['openai_compatible', 'anthropic', 'gemini_api', 'ollama'];
const NEW_PI_PROVIDER = '__new_pi_provider__';

function providerFields(existing, forPi = false) {
  const isEdit = Boolean(existing?.id);
  const initialAuthMode = existing?.secret_ref?.startsWith('env:') ? 'env' : 'key';
  return `
      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="pf-name">提供方名称</label>
          <input id="pf-name" class="input" type="text" required maxlength="80" placeholder="例如：DeepSeek / OpenRouter / 本地 Ollama" value="${escapeHtml(
            existing?.name || '',
          )}" />
        </div>
        <div class="field-group">
          <label class="ins-label" for="pf-proto">协议类型</label>
          <select id="pf-proto" class="select">
            ${Object.entries(PROTOCOL_LABELS)
              .filter(([k]) => !forPi || PI_PROTOCOLS.includes(k))
              .map(
                ([k, v]) =>
                  `<option value="${k}" ${(existing?.protocol || 'openai_compatible') === k ? 'selected' : ''}>${escapeHtml(
                    v,
                  )}</option>`,
              )
              .join('')}
          </select>
        </div>
      </div>
      <div class="field-group">
        <label class="ins-label" for="pf-url">Base URL</label>
        <input id="pf-url" class="input mono" type="url" required placeholder="例如：https://api.deepseek.com 或 http://127.0.0.1:11434" value="${escapeHtml(
          existing?.base_url || '',
        )}" />
      </div>
      <div class="field-group">
        <div class="field-head">
          <span class="ins-label">凭据方式（不明文存数据库）</span>
          <div class="segmented">
            <button type="button" class="seg-btn${initialAuthMode === 'key' ? ' active' : ''}" data-auth-mode="key">存系统凭据库</button>
            <button type="button" class="seg-btn${initialAuthMode === 'env' ? ' active' : ''}" data-auth-mode="env">环境变量引用</button>
            <button type="button" class="seg-btn" data-auth-mode="none">无需凭据</button>
          </div>
        </div>
        <input id="pf-key" autocomplete="new-password" class="input mono" type="password" placeholder="${
          isEdit && existing.secret_ref ? '留空保持原密钥不变，输入新 Key 将更新' : '输入 API Key（自动交给系统 Keyring 保存）'
        }" ${initialAuthMode !== 'key' ? 'hidden' : ''} />
        <input id="pf-env" class="input mono" type="text" placeholder="env:MY_API_KEY" value="${escapeHtml(
          existing?.secret_ref?.startsWith('env:') ? existing.secret_ref : '',
        )}" ${initialAuthMode !== 'env' ? 'hidden' : ''} />
      </div>
      <details class="sub-details">
        <summary>高级设置：自定义请求头（headers）与额外请求体（extra_body）</summary>
        <div class="sub-details-body">
          <div class="field-group">
            <label class="ins-label" for="pf-headers">默认 Headers（JSON 对象）</label>
            <textarea id="pf-headers" class="textarea mono" rows="2" placeholder='{"HTTP-Referer":"http://localhost"}'>${escapeHtml(
              existing?.headers && Object.keys(existing.headers).length ? JSON.stringify(existing.headers, null, 2) : '',
            )}</textarea>
          </div>
          <div class="field-group">
            <label class="ins-label" for="pf-extra">默认 Extra Body（JSON 对象）</label>
            <textarea id="pf-extra" class="textarea mono" rows="2" placeholder='{}'>${escapeHtml(
              existing?.extra_body && Object.keys(existing.extra_body).length ? JSON.stringify(existing.extra_body, null, 2) : '',
            )}</textarea>
          </div>
        </div>
      </details>
  `;
}

function bindProviderFields(dialog, forPi = false) {
  let authMode = dialog.querySelector('[data-auth-mode].active').dataset.authMode;
  const keyInput = dialog.querySelector('#pf-key');
  const envInput = dialog.querySelector('#pf-env');
  dialog.querySelectorAll('[data-auth-mode]').forEach((btn) => {
    btn.onclick = () => {
      authMode = btn.dataset.authMode;
      dialog.querySelectorAll('[data-auth-mode]').forEach((x) => x.classList.toggle('active', x === btn));
      keyInput.hidden = authMode !== 'key';
      envInput.hidden = authMode !== 'env';
    };
  });
  return () => {
    const headersRaw = dialog.querySelector('#pf-headers').value.trim();
    const extraRaw = dialog.querySelector('#pf-extra').value.trim();
    const payload = {
      name: dialog.querySelector('#pf-name').value.trim(),
      protocol: dialog.querySelector('#pf-proto').value,
      base_url: dialog.querySelector('#pf-url').value.trim(),
      enabled: forPi || dialog.querySelector('#pf-enabled').checked,
      headers: headersRaw ? JSON.parse(headersRaw) : {},
      extra_body: extraRaw ? JSON.parse(extraRaw) : {},
    };
    if (authMode === 'key' && keyInput.value.trim()) {
      payload.api_key = keyInput.value.trim();
    } else if (authMode === 'env' && envInput.value.trim()) {
      payload.secret_ref = envInput.value.trim();
    } else if (authMode === 'none') {
      payload.secret_ref = null;
    } else if (forPi) {
      throw new Error(authMode === 'env' ? '请填写环境变量引用，例如 env:MY_API_KEY' : '请输入 API Key，或选「无需凭据」');
    }
    return payload;
  };
}

export function openProviderModal(existing) {
  if (!DIRECT_API_IMPORT) return;
  const isEdit = Boolean(existing?.id);
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${isEdit ? '编辑 API 提供方' : '添加 API / 模型网关提供方'}</h2>
        <p class="modal-sub">支持 OpenAI 兼容（DeepSeek / OpenRouter / vLLM）、Anthropic、Gemini API、Ollama、Webhook</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="prov-form" class="modal-body" autocomplete="off">
      <div id="prov-err" class="form-error" hidden></div>
      ${providerFields(existing)}
    </form>
    <div class="modal-foot">
      <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
        <input id="pf-enabled" type="checkbox" ${existing ? (existing.enabled ? 'checked' : '') : 'checked'} />
        启用此提供方
      </label>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="prov-form" class="btn btn-primary" id="pf-submit">${isEdit ? '保存更改' : '保存提供方'}</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const readProvider = bindProviderFields(dialog);
      dialog.querySelector('#prov-form').onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#prov-err');
        const btn = dialog.querySelector('#pf-submit');
        errBox.hidden = true;
        try {
          const payload = readProvider();
          btn.disabled = true;
          const saved = isEdit ? await api.updateProvider(existing.id, payload) : await api.createProvider(payload);
          await refreshSourcesData();
          closeModal();
          renderHub();
          toast(`提供方「${saved.name}」已保存，可点「测试连通」拉取模型`);
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

export async function openRegisteredAgent(aid, prefill = {}) {
  try {
    const [agent] = await Promise.all([api.getAgent(aid), loadAgentModels([aid])]);
    openAgentModal(agent, prefill);
  } catch (err) {
    toast('读取 Agent 配置失败：' + err.message);
  }
}

export function openAgentModal(existing, prefill = {}) {
  const isEdit = Boolean(existing?.id);
  const src = existing?.source_config || {};
  const kinds = Object.entries(SOURCE_KIND_LABELS).filter(([kind]) => {
    if (DIRECT_API_IMPORT || kind === existing?.source_kind) return true;
    if (kind === 'webhook') return state.providers.some(p => p.protocol === 'webhook');
    return kind !== 'api';
  });
  const requestedKind = isEdit ? existing.source_kind : prefill.source_kind;
  const initKind = kinds.some(([kind]) => kind === requestedKind) ? requestedKind : 'cli';
  const initRunner = isEdit ? existing.runner || 'claude' : prefill.runner || 'claude';
  const initProvider = isEdit ? src.provider_id || '' : DIRECT_API_IMPORT ? prefill.provider_id || '' : '';
  const initAccount = isEdit ? src.account_id || '' : prefill.account_id || '';
  const initBorrow = isEdit ? src.borrow_runner || '' : '';
  const initParams = src.params || {};

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${isEdit ? `编辑 Agent · ${escapeHtml(agentLabel(existing))}` : '新建 Agent'}</h2>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="ag-form" data-agent="${escapeHtml(existing?.id || '')}" class="modal-body">
      <div id="ag-err" class="form-error" hidden></div>
      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="ag-name">Agent 名称</label>
          <input id="ag-name" class="input" type="text" required maxlength="80" placeholder="例如：DeepSeek 架构审查 / Claude 前端" value="${escapeHtml(
            isEdit ? existing.name : prefill.name || '',
          )}" />
        </div>
        <div class="field-group">
          <label class="ins-label" for="ag-kind">接入来源类型</label>
          <select id="ag-kind" class="select" ${existing?.core ? 'disabled' : ''}>
            ${kinds
              .map(([k, v]) => `<option value="${k}" ${initKind === k ? 'selected' : ''}>${escapeHtml(v)} (${k})</option>`)
              .join('')}
          </select>
        </div>
      </div>

      <!-- CLI / local_profile runner & account -->
      <div id="ag-cli-section" class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="ag-runner">客户端</label>
          <select id="ag-runner" class="select" ${existing?.core ? 'disabled' : ''}>
            ${state.runners.map((r) => `<option value="${escapeHtml(r.runner)}" ${initRunner === r.runner ? 'selected' : ''}>${escapeHtml(r.runner === 'gemini' ? 'Gemini CLI / Antigravity' : r.client_name || BRAND[r.runner]?.name || r.runner)}</option>`).join('')}
          </select>
        </div>
        <div class="field-group">
          <label class="ins-label" for="ag-account">使用的客户端账号</label>
          <select id="ag-account" class="select"></select>
        </div>
      </div>

      <div class="field-group" id="ag-adapter-wrap" hidden>
        <label class="ins-label" for="ag-adapter">本地命令协议</label>
        <select id="ag-adapter" class="select">
          ${Object.entries({json:'自定义 JSON',text:'纯文本',pi:'Pi',opencode:'OpenCode',qwen:'Qwen Code',aider:'Aider',dsh:'DeepSeek Harness'})
            .map(([id,name]) => `<option value="${id}"${(src.adapter || prefill.adapter) === id ? ' selected' : ''}>${name}</option>`).join('')}
        </select>
      </div>
      <!-- API / Webhook / HTTP MCP provider & borrow_runner -->
      <div id="ag-api-section" class="form-grid-2" hidden>
        <div class="field-group">
          <label class="ins-label" for="ag-provider">${DIRECT_API_IMPORT ? 'API 提供方' : '已配置的 Webhook'}</label>
          <select id="ag-provider" class="select">
            <option value="">— 选择提供方 —</option>
            ${DIRECT_API_IMPORT ? `<option value="${NEW_PI_PROVIDER}" hidden>＋ 导入新 API</option>` : ''}
            ${!DIRECT_API_IMPORT && initProvider && !state.providers.some(p => p.id === initProvider)
              ? `<option value="${escapeHtml(initProvider)}" selected hidden>保留原绑定</option>` : ''}
            ${state.providers.filter(p => DIRECT_API_IMPORT || p.id === initProvider || p.protocol === 'webhook')
              .map(
                (p) =>
                  `<option value="${escapeHtml(p.id)}" ${initProvider === p.id ? 'selected' : ''}>${escapeHtml(
                    p.name,
                  )} (${escapeHtml(p.protocol)})</option>`,
              )
              .join('')}
          </select>
          <span class="card-actor-role" id="ag-pi-hint" hidden></span>
        </div>
        <div class="field-group" id="ag-borrow-wrap">
          <label class="ins-label" for="ag-borrow">借壳原生 CLI 工具链（可选）</label>
          <select id="ag-borrow" class="select">
            <option value="" ${!initBorrow ? 'selected' : ''}>不借壳（使用内置 API Runner）</option>
            <option value="claude" ${initBorrow === 'claude' ? 'selected' : ''}>借壳 Claude Code（需 Anthropic 协议）</option>
            <option value="gpt" ${initBorrow === 'gpt' ? 'selected' : ''}>借壳 Codex（需 OpenAI 兼容协议）</option>
          </select>
        </div>
      </div>

      <fieldset id="ag-pi-fields" class="field-group" hidden disabled></fieldset>
      <!-- Custom CLI / ACP / MCP command -->
      <div id="ag-cmd-section" class="field-group" hidden>
        <label class="ins-label" for="ag-cmd">启动命令与参数（JSON 数组）</label>
        <input id="ag-cmd" class="input mono" type="text" placeholder='["python", "E:/scripts/my_agent.py"]' value="${escapeHtml(
          Array.isArray(src.command) ? JSON.stringify(src.command) : '',
        )}" />
        <input id="ag-tool-name" class="input mono" type="text" style="margin-top:6px" placeholder="MCP 入口 tool_name（仅 MCP 需要）" value="${escapeHtml(
          src.tool_name || '',
        )}" hidden />
      </div>

      <!-- Model & Effort (two-level cascading from model_options[]) -->
      <div id="ag-catalog-bar" class="ag-catalog-bar"></div>
      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="ag-model-sel">模型</label>
          <select id="ag-model-sel" class="select mono"></select>
          <input id="ag-model" class="input mono" type="text" style="margin-top:5px" placeholder="手填模型 ID（留空使用默认）" value="${escapeHtml(
            existing?.model || '',
          )}" hidden />
        </div>
        <div class="field-group">
          <label class="ins-label" for="ag-effort">推理档位（仅限所选模型支持）</label>
          <select id="ag-effort" class="select"></select>
        </div>
      </div>

      <!-- Advanced Generation Params -->
      <details class="sub-details" ${Object.keys(initParams).length ? 'open' : ''}>
        <summary>模型生成与请求参数</summary>
        <div class="sub-details-body">
          <div class="form-grid-2">
            <div class="field-group">
              <label class="ins-label" for="ag-temp">Temperature (0~2)</label>
              <input id="ag-temp" class="input mono" type="number" step="0.05" min="0" max="2" value="${escapeHtml(
                initParams.temperature ?? '',
              )}" />
            </div>
            <div class="field-group">
              <label class="ins-label" for="ag-top-p">Top P (0~1)</label>
              <input id="ag-top-p" class="input mono" type="number" step="0.05" min="0" max="1" value="${escapeHtml(
                initParams.top_p ?? '',
              )}" />
            </div>
            <div class="field-group">
              <label class="ins-label" for="ag-budget">Thinking Budget (tokens)</label>
              <input id="ag-budget" class="input mono" type="number" min="0" max="2000000" value="${escapeHtml(
                initParams.thinking_budget ?? '',
              )}" />
            </div>
            <div class="field-group">
              <label class="ins-label" for="ag-max-tokens">Max Tokens</label>
              <input id="ag-max-tokens" class="input mono" type="number" min="1" max="2000000" value="${escapeHtml(
                initParams.max_tokens ?? '',
              )}" />
            </div>
            <div class="field-group">
              <label class="ins-label" for="ag-timeout">超时秒数 (timeout_sec)</label>
              <input id="ag-timeout" class="input mono" type="number" min="1" max="3600" value="${escapeHtml(
                initParams.timeout_sec ?? '',
              )}" />
            </div>
            <div class="field-group" ${DIRECT_API_IMPORT ? '' : 'hidden'}>
              <label class="ins-label" for="ag-api-mode">OpenAI 兼容接口形态</label>
              <select id="ag-api-mode" class="select">
                <option value="">默认 (chat)</option>
                <option value="chat" ${initParams.api === 'chat' ? 'selected' : ''}>Chat Completions</option>
                <option value="responses" ${initParams.api === 'responses' ? 'selected' : ''}>Responses API</option>
              </select>
            </div>
          </div>
          <label ${DIRECT_API_IMPORT ? '' : 'hidden'} style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
            <input id="ag-stream" type="checkbox" ${initParams.stream !== false ? 'checked' : ''} />
            开启流式输出（stream）
          </label>
          <div class="field-group">
            <label class="ins-label" for="ag-extra-body">Extra Body（JSON 对象，可选）</label>
            <textarea id="ag-extra-body" class="textarea mono" rows="2" placeholder='{}'>${escapeHtml(
              initParams.extra_body ? JSON.stringify(initParams.extra_body) : '',
            )}</textarea>
          </div>
        </div>
      </details>

      <div class="field-group">
        <label class="ins-label" for="ag-prompt">全局角色卡（所有项目和群聊）</label>
        <textarea id="ag-prompt" class="textarea" rows="3" maxlength="16000" placeholder="描述该 Agent 的专长、审查标准或风格要求…">${escapeHtml(
          isEdit ? existing.role_prompt || '' : prefill.role_prompt || '',
        )}</textarea>
      </div>
    </form>
    <div class="modal-foot">
      <span></span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="ag-form" class="btn btn-primary" id="ag-submit">${isEdit ? '保存更改' : '创建 Agent'}</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const kindSel = dialog.querySelector('#ag-kind');
      const runnerSel = dialog.querySelector('#ag-runner');
      const accSel = dialog.querySelector('#ag-account');
      const provSel = dialog.querySelector('#ag-provider');
      const adapterSel = dialog.querySelector('#ag-adapter');
      const isPi = () => kindSel.value === 'custom_cli' && adapterSel.value === 'pi';
      const addingPiApi = () => DIRECT_API_IMPORT && isPi() && provSel.value === NEW_PI_PROVIDER;
      const piFields = dialog.querySelector('#ag-pi-fields');
      const agentForm = dialog.querySelector('#ag-form');
      let readPiProvider;
      const usesProvider = () => ['api','webhook','mcp'].includes(kindSel.value) || isPi();
      const cliSec = dialog.querySelector('#ag-cli-section');
      const apiSec = dialog.querySelector('#ag-api-section');
      const borrowWrap = dialog.querySelector('#ag-borrow-wrap');
      const cmdSec = dialog.querySelector('#ag-cmd-section');
      const toolNameEl = dialog.querySelector('#ag-tool-name');
      const modelSel = dialog.querySelector('#ag-model-sel');
      const modelInput = dialog.querySelector('#ag-model');
      const effortSel = dialog.querySelector('#ag-effort');
      const catalogBar = dialog.querySelector('#ag-catalog-bar');

      let selectedAccount = initAccount;
      let selectedModel = existing?.model || '';
      let selectedEffort = existing?.effort || 'auto';
      let manualMode = false;
      let currentCatalog = { client_name: '', login_account_id: null, models: [], manual_efforts: ['auto'] };
      let catalogSerial = 0;

      const resolveModalCatalog = () => {
        const k = kindSel.value;
        if (isPi() && !provSel.value && src.provider_id) {
          const local = src.local_catalog || {};
          return normalizeModelsResponse({source:'pi', client_name:'Pi 本机', models:local.models || {}});
        }
        if (isEdit && existing.source_kind === k && !(isPi() && provSel.value) &&
            (k === 'acp' || (adapterSel.value === src.adapter && state.modelsByAgent.get(existing.id)?.can_refresh_models))) {
          return state.modelsByAgent.get(existing.id) || normalizeModelsResponse({ source: k, client_name: existing.name });
        }
        if (usesProvider() && provSel.value) {
          const p = state.providers.find((x) => x.id === provSel.value);
          const norm = normalizeModelsResponse({
            source: 'api',
            client_id: 'api',
            client_name: p?.name || '',
            provider_id: p?.id || null,
            login_account_id: null,
            models: p?.models || {},
          });
          return { ...norm, manual_efforts: ['auto', 'minimal', 'low', 'medium', 'high', 'max'] };
        }
        if (k === 'cli' || k === 'local_profile') {
          const r = runnerSel.value;
          const accId = accSel.value;
          // Prefer live agent catalog when editing with unchanged runner + account
          if (isEdit && existing.runner === r && (accId || '') === (src.account_id || '') && state.modelsByAgent.has(existing.id)) {
            return state.modelsByAgent.get(existing.id);
          }
          if (accId) {
            const acc = state.accounts.find((a) => a.id === accId);
            if (acc) {
              return normalizeModelsResponse({
                source: 'account',
                client_id: acc.client_id || r,
                client_name: acc.client_name || BRAND[r]?.name || r,
                login_account_id: acc.login_account_id || acc.id,
                login_status: acc.status,
                models: acc.models || {},
              });
            }
          }
          const defAcc = state.accounts.find((a) => a.id === r) || state.accounts.find((a) => a.runner === r);
          if (defAcc) {
            return normalizeModelsResponse({
              source: 'account',
              client_id: defAcc.client_id || r,
              client_name: defAcc.client_name || BRAND[r]?.name || r,
              login_account_id: defAcc.login_account_id || defAcc.id,
              login_status: defAcc.status,
              models: defAcc.models || {},
            });
          }
        }
        return {
          source: 'manual',
          client_name: SOURCE_KIND_LABELS[k] || k,
          login_account_id: null,
          models: [],
          manual_efforts: ['auto', 'minimal', 'low', 'medium', 'high', 'max'],
        };
      };

      const renderEffortOptions = () => {
        const k = kindSel.value;
        const mId = manualMode ? modelInput.value.trim() : modelSel.value;
        const found = (currentCatalog.models || []).find((m) => m.id === mId);
        let efforts;
        if (found) {
          efforts = found.efforts?.length ? found.efforts : ['auto'];
        } else if (k === 'api' || k === 'custom_cli' || (manualMode && k !== 'acp')) {
          efforts = ['auto', 'minimal', 'low', 'medium', 'high', 'max'];
        } else {
          efforts = currentCatalog.manual_efforts?.length ? currentCatalog.manual_efforts : ['auto'];
        }
        if (currentCatalog.can_refresh_models && !currentCatalog.catalog_loaded && selectedModel === existing?.model &&
            selectedEffort === existing?.effort && !efforts.includes(selectedEffort)) {
          efforts = [...efforts, selectedEffort];
        }
        if (!efforts.includes(selectedEffort)) selectedEffort = efforts[0] || 'auto';
        effortSel.innerHTML = efforts
          .map(
            (lv) =>
              `<option value="${escapeHtml(lv)}" ${selectedEffort === lv ? 'selected' : ''}>${escapeHtml(
                EFFORT_LABELS[lv] || lv,
              )} (${escapeHtml(lv)})</option>`,
          )
          .join('');
        effortSel.value = selectedEffort;
      };

      const renderCatalogControls = () => {
        currentCatalog = resolveModalCatalog();
        const opts = currentCatalog.models || [];
        const harness = kindSel.value === 'custom_cli' && adapterSel.value === 'dsh';
        const piApi = isPi() && Boolean(provSel.value);
        if (piApi && !opts.length) manualMode = true;
        modelInput.placeholder = piApi ? '必填，填写提供方的模型 ID' : harness ? 'provider/model' : '手填模型 ID（留空使用默认）';
        modelInput.required = piApi && manualMode;
        const knownIds = opts.map((m) => m.id);
        if (selectedModel && !knownIds.includes(selectedModel)) {
          manualMode = true;
        }
        modelSel.innerHTML =
          `<option value="" ${!selectedModel && !manualMode ? 'selected' : ''} ${piApi ? 'disabled' : ''}>${piApi ? '选择模型' : '使用默认模型'}</option>` +
          opts
            .map(
              (m) =>
                `<option value="${escapeHtml(m.id)}" ${!manualMode && selectedModel === m.id ? 'selected' : ''}>${escapeHtml(
                  m.name || m.id,
                )}</option>`,
            )
            .join('') +
          `<option value="__custom__" ${manualMode ? 'selected' : ''}>手填模型 ID…</option>`;
        modelInput.hidden = !manualMode;
        if (manualMode) modelInput.value = selectedModel;

        const cName = currentCatalog.client_name || '';
        const loginAccId = currentCatalog.login_account_id || null;
        const loginAcc = loginAccId ? state.accounts.find((a) => a.id === loginAccId) : null;
        const isPending = loginAcc?.status === 'logging_in';
        const emptyHint = addingPiApi() ? '可直接填模型 ID，也可保存接口后读取模型。' :
          harness ? '选择模型或手填 provider/model，留空沿用本机配置。' : !opts.length
          ? loginAccId
            ? `当前「${cName || '客户端'}」模型目录为空，请先登录或刷新模型`
            : provSel.value && usesProvider()
              ? '当前提供方尚未拉取模型，可点击「刷新模型」或手填模型 ID'
              : currentCatalog.can_refresh_models ? '从此 Agent 读取可选模型' : '未提供枚举模型，可直接手填模型 ID'
          : `${cName || '当前来源'} · ${opts.length} 个可用模型`;

        catalogBar.innerHTML = `
          <span class="card-actor-role">${escapeHtml(localIssue(currentCatalog) || emptyHint)}</span>
          <div style="display:flex;gap:5px;flex-shrink:0">
            ${
              loginAccId
                ? resumeLoginButton(loginAcc) || resumeLoginButton(currentCatalog) || `<button type="button" class="btn btn-secondary btn-xs" id="ag-login-btn" ${isPending ? 'disabled' : ''}>${
                    isPending ? '等待授权…' : `登录 ${escapeHtml(cName || '客户端')}`
                  }</button>
                  <button type="button" class="btn btn-ghost btn-xs" id="ag-check-btn" ${isPending ? 'disabled' : ''}>刷新模型</button>`
                : currentCatalog.can_refresh_models || currentCatalog.login_input
                  ? localLoginControls(currentCatalog) + (currentCatalog.can_refresh_models ? `<button type="button" class="btn btn-secondary btn-xs" id="ag-acp-models">${currentCatalog.workbuddy_auth ? '验证会话并刷新模型' : '读取模型'}</button>` : '')
                : provSel.value && usesProvider()
                  ? `<button type="button" class="btn btn-ghost btn-xs" id="ag-test-prov-btn">${addingPiApi() ? '保存 API 并读取模型' : '刷新模型'}</button>`
                  : ''
            }
          </div>
        `;

        bindLocalControls(catalogBar);
        const acpRefresh = catalogBar.querySelector('#ag-acp-models');
        if (acpRefresh) acpRefresh.onclick = async () => {
          const label = acpRefresh.textContent;
          acpRefresh.disabled = true;
          acpRefresh.textContent = '正在读取…';
          const serial = ++catalogSerial;
          try {
            const catalog = normalizeModelsResponse(await api.refreshAgentModels(existing.id));
            if (serial !== catalogSerial) return;
            state.modelsByAgent.set(existing.id, catalog);
            hooks.onCatalogChanged();
            if (acpRefresh.isConnected) {
              manualMode = Boolean(selectedModel) && !catalog.models.some((m) => m.id === selectedModel);
              renderCatalogControls();
              toast(localIssue(catalog) || (catalog.models.length ? `已读取 ${catalog.models.length} 个模型` : '此 Agent 未提供模型列表'));
            }
          } catch (err) {
            toast('读取模型失败：' + err.message);
          } finally {
            acpRefresh.disabled = false;
            acpRefresh.textContent = label;
          }
        };

        const bindAuthAction = (btn, isLogin) => {
          if (!btn || !loginAccId) return;
          btn.onclick = async () => {
            const serial = ++catalogSerial;
            btn.disabled = true;
            try {
              const useAgentApi = isEdit && existing.runner === runnerSel.value && (accSel.value || '') === (src.account_id || '');
              if (isLogin) {
                const res = useAgentApi ? await api.agentLogin(existing.id, true) : await api.accountLogin(loginAccId);
                openNativeLoginDialog(res.login_input);
              } else {
                if (useAgentApi) await api.checkAgentCli(existing.id);
                else await api.accountCheck(loginAccId);
              }
              await Promise.all([refreshSourcesData(), loadAgentModels(isEdit ? [existing.id, runnerSel.value] : [runnerSel.value])]);
              if (!dialog.isConnected || serial !== catalogSerial) return;
              hooks.onCatalogChanged();
              syncSections();
              toast(isLogin ? '登录请求已提交，完成后自动更新目录' : '已刷新状态与模型目录');
            } catch (err) {
              toast(err.message);
              if (dialog.isConnected && serial === catalogSerial) syncSections();
            }
          };
        };
        bindAuthAction(catalogBar.querySelector('#ag-login-btn'), true);
        bindAuthAction(catalogBar.querySelector('#ag-check-btn'), false);
        const testProvBtn = catalogBar.querySelector('#ag-test-prov-btn');
        if (testProvBtn) {
          testProvBtn.onclick = async () => {
            if (provSel.disabled) return;
            const serial = ++catalogSerial;
            testProvBtn.disabled = true;
            try {
              const pid = await ensureProvider();
              if (!agentForm.isConnected || serial !== catalogSerial) return;
              const res = await api.testProvider(pid);
              await Promise.all([refreshSourcesData(), loadAgentModels()]);
              if (!agentForm.isConnected || serial !== catalogSerial) return;
              hooks.onCatalogChanged();
              if (!selectedModel) manualMode = false;
              syncSections();
              toast(`已刷新提供方模型（${Object.keys(res.models || {}).length} 项）`);
            } catch (err) {
              toast('刷新失败：' + err.message);
              if (dialog.isConnected) testProvBtn.disabled = false;
            }
          };
        }

        renderEffortOptions();
      };

      const syncSections = () => {
        const k = kindSel.value;
        cliSec.hidden = !(k === 'cli' || k === 'local_profile');
        apiSec.hidden = !usesProvider() || (!DIRECT_API_IMPORT && k !== 'webhook');
        dialog.querySelector('#ag-adapter-wrap').hidden = k !== 'custom_cli';
        const hint = dialog.querySelector('#ag-pi-hint');
        hint.hidden = !DIRECT_API_IMPORT || !isPi();
        const supported = state.providers.filter(p => p.enabled !== false && p.enabled !== 0 && PI_PROTOCOLS.includes(p.protocol));
        provSel.options[0].textContent = isPi() ? '使用 Pi 本机配置' : '— 选择提供方 —';
        for (const option of provSel.options) {
          if (option.value === NEW_PI_PROVIDER) {
            option.hidden = option.disabled = !isPi();
            continue;
          }
          option.disabled = Boolean(isPi() && option.value && !supported.some(p => p.id === option.value));
          if (!DIRECT_API_IMPORT && k === 'webhook' && option.value) {
            option.hidden = option.disabled = !state.providers.some(p => p.id === option.value && p.protocol === 'webhook');
          }
        }
        piFields.hidden = piFields.disabled = !addingPiApi();
        if (addingPiApi() && !readPiProvider) {
          piFields.innerHTML = providerFields(null, true);
          readPiProvider = bindProviderFields(piFields, true);
        }
        if (!hint.hidden) hint.textContent = addingPiApi() ? '保存后由 Pi 使用此 API。' : '可选择已有接口、导入新 API 或使用 Pi 本机配置。';
        borrowWrap.hidden = !DIRECT_API_IMPORT || k !== 'api';
        cmdSec.hidden = !(k === 'custom_cli' || k === 'acp' || k === 'mcp');
        toolNameEl.hidden = k !== 'mcp';

        // Populate unique real accounts for selected runner (plus existing account_id if legacy alias)
        const r = runnerSel.value;
        const matchingAccs = state.accounts.filter(
          (a) => a.runner === r && (a.id === (a.login_account_id || a.id) || a.id === selectedAccount),
        );
        if (selectedAccount && !matchingAccs.some((a) => a.id === selectedAccount)) {
          selectedAccount = '';
        }
        accSel.innerHTML =
          `<option value="">跟随默认（${escapeHtml(state.runners.find(info => info.runner === r)?.client_name || r)}）</option>` +
          matchingAccs
            .map(
              (a) =>
                `<option value="${escapeHtml(a.id)}" ${a.id === selectedAccount ? 'selected' : ''}>${escapeHtml(
                  a.label || a.id,
                )}${a.client_name && a.client_name !== a.label ? ` · ${escapeHtml(a.client_name)}` : ''} (${escapeHtml(
                  LOGIN_LABELS[a.status] || a.status,
                )})</option>`,
            )
            .join('');
        accSel.value = selectedAccount;

        renderCatalogControls();
      };

      // Keep the new provider selected if model discovery or the Agent save fails.
      // Retrying the edit must not create a second keyring entry.
      const ensureProvider = async () => {
        if (!addingPiApi()) return provSel.value;
        for (const field of piFields.querySelectorAll('input')) {
          if (!field.reportValidity()) throw new Error('请完整填写 API 提供方信息');
        }
        const payload = readPiProvider();
        const serial = catalogSerial;
        const submit = dialog.querySelector('#ag-submit');
        const busy = submit.disabled;
        submit.disabled = provSel.disabled = piFields.disabled = true;
        try {
          const saved = await api.createProvider(payload);
          state.providers = [...state.providers.filter(p => p.id !== saved.id), saved];
          if (!agentForm.isConnected || serial !== catalogSerial) throw new Error('API 已保存，配置已切换，请重新选择');
          provSel.add(new Option(saved.name + ' (' + saved.protocol + ')', saved.id));
          provSel.value = saved.id;
          piFields.replaceChildren();
          readPiProvider = null;
          syncSections();
          return saved.id;
        } finally {
          submit.disabled = busy;
          provSel.disabled = false;
          piFields.disabled = !addingPiApi();
        }
      };
      const resetSelection = () => {
        selectedModel = '';
        selectedEffort = 'auto';
        manualMode = false;
        catalogSerial++;
      };
      kindSel.onchange = adapterSel.onchange = () => {
        resetSelection();
        // Returning to the original source must not detach a hidden legacy binding.
        const restore = !DIRECT_API_IMPORT && initProvider && kindSel.value === initKind &&
          (initKind !== 'custom_cli' || adapterSel.value === src.adapter);
        provSel.value = restore ? initProvider : '';
        if (restore) {
          selectedModel = existing.model || '';
          selectedEffort = existing.effort || 'auto';
        }
        if (DIRECT_API_IMPORT) dialog.querySelector('#ag-api-mode').value = '';
        syncSections();
      };
      runnerSel.onchange = () => {
        selectedAccount = '';
        resetSelection();
        syncSections();
      };
      accSel.onchange = () => {
        selectedAccount = accSel.value;
        resetSelection();
        renderCatalogControls();
      };
      provSel.onchange = () => {
        resetSelection();
        dialog.querySelector('#ag-api-mode').value = '';
        syncSections();
      };
      modelSel.onchange = () => {
        modelInput.required = isPi() && Boolean(provSel.value) && modelSel.value === '__custom__';
        if (modelSel.value === '__custom__') {
          manualMode = true;
          modelInput.hidden = false;
          modelInput.value = selectedModel;
          modelInput.focus();
        } else {
          manualMode = false;
          selectedModel = modelSel.value;
          modelInput.hidden = true;
          modelInput.value = selectedModel;
        }
        renderEffortOptions();
      };
      modelInput.oninput = () => {
        selectedModel = modelInput.value.trim();
        renderEffortOptions();
      };
      effortSel.onchange = () => {
        selectedEffort = effortSel.value || 'auto';
      };

      agentForm.addEventListener('catalogchange', renderCatalogControls);
      if (DIRECT_API_IMPORT && prefill.importApi && isPi()) {
        resetSelection();
        provSel.value = NEW_PI_PROVIDER;
        dialog.querySelector('#ag-api-mode').value = '';
      }
      syncSections();
      if (isEdit && currentCatalog.can_refresh_models && !currentCatalog.catalog_loaded && !currentCatalog.workbuddy_auth) {
        catalogBar.querySelector('#ag-acp-models')?.click();
      } else if (isEdit) {
        const serial = ++catalogSerial;
        void api
          .getAgentModels(existing.id)
          .then((resp) => {
            if (serial !== catalogSerial) return;
            state.modelsByAgent.set(existing.id, normalizeModelsResponse(resp));
            if (kindSel.isConnected) renderCatalogControls();
          })
          .catch(() => {});
      }

      agentForm.onsubmit = async (e) => {
        e.preventDefault();
        const errBox = dialog.querySelector('#ag-err');
        const btn = dialog.querySelector('#ag-submit');
        errBox.hidden = true;

        try {
          const k = kindSel.value;
          const finalModel = (manualMode ? modelInput.value : modelSel.value).trim() || null;
          const payload = {
            name: dialog.querySelector('#ag-name').value.trim(),
            model: finalModel,
            effort: effortSel.value || 'auto',
            role_prompt: dialog.querySelector('#ag-prompt').value,
          };
          if (!existing?.core) payload.source_kind = k;

          if (k === 'cli' || k === 'local_profile') {
            if (!existing?.core) payload.runner = runnerSel.value;
            payload.account_id = accSel.value || null;
          } else if (k === 'api' || k === 'webhook') {
            if (!provSel.value) throw new Error('请选择一个 API 提供方');
            payload.provider_id = provSel.value;
            if (k === 'api') payload.borrow_runner = dialog.querySelector('#ag-borrow').value || null;
          } else if (k === 'custom_cli' || k === 'acp' || k === 'mcp') {
            if (k === 'custom_cli') {
              payload.adapter = adapterSel.value;
              payload.provider_id = isPi() && provSel.value || null;
              if (payload.provider_id && !finalModel) throw new Error('请为 Pi 选择 API 模型');
            }
            if (k === 'mcp' && provSel.value) {
              payload.provider_id = provSel.value;
            } else {
              const input = dialog.querySelector('#ag-cmd').value.trim();
              const tokens = input.startsWith('[') ? JSON.parse(input) : input.split(/\s+/).filter(Boolean);
              if (!Array.isArray(tokens) || !tokens.length || !tokens.every((v) => typeof v === 'string' && v)) {
                throw new Error('请填写可执行文件和参数');
              }
              payload.command = tokens;
            }
            if (k === 'mcp' && toolNameEl.value.trim()) payload.tool_name = toolNameEl.value.trim();
          }

          const params = {};
          const num = (sel, isInt = false) => {
            const v = dialog.querySelector(sel).value.trim();
            if (!v) return null;
            return isInt ? parseInt(v, 10) : parseFloat(v);
          };
          const temp = num('#ag-temp');
          if (temp !== null) params.temperature = temp;
          const topP = num('#ag-top-p');
          if (topP !== null) params.top_p = topP;
          const budget = num('#ag-budget', true);
          if (budget !== null) params.thinking_budget = budget;
          const maxTok = num('#ag-max-tokens', true);
          if (maxTok !== null) params.max_tokens = maxTok;
          const timeoutSec = num('#ag-timeout', true);
          if (timeoutSec !== null) params.timeout_sec = timeoutSec;
          if (k === 'api' || (isPi() && provSel.value)) {
            if (DIRECT_API_IMPORT) params.api = dialog.querySelector('#ag-api-mode').value || null;
            if (DIRECT_API_IMPORT && k === 'api') params.stream = dialog.querySelector('#ag-stream').checked;
          } else if (initParams.api) params.api = null;
          const extraStr = dialog.querySelector('#ag-extra-body').value.trim();
          if (extraStr) params.extra_body = JSON.parse(extraStr);
          if (Object.keys(params).length) payload.params = params;

          btn.disabled = true;
          if (addingPiApi()) payload.provider_id = await ensureProvider();
          const saved = isEdit ? await api.updateAgent(existing.id, payload) : await api.createAgent(payload);
          await Promise.all([refreshSourcesData(), loadAgentModels([saved.id])]);
          closeModal();
          if (state.view === 'hub') renderHub();
          hooks.onCatalogChanged();
          toast(isEdit ? `已保存 Agent「${saved.name}」` : `已创建 Agent「${saved.name}」`);
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

async function openFavoritesModal(agent) {
  if (!agent) return;
  let favs = {};
  try {
    favs = (await api.getAgentFavorites(agent.id)).favorites || {};
  } catch {
    favs = {};
  }
  const renderModal = () => {
    openModal(
      `
      <div class="modal-head">
        <div>
          <h2 class="modal-title">常用模型收藏与别名 · ${escapeHtml(agent.name)}</h2>
          <p class="modal-sub">把长模型 ID 设为易读短名，在群聊下拉框置顶显示</p>
        </div>
        <button type="button" class="icon-btn" data-close-modal>✕</button>
      </div>
      <div class="modal-body">
        <div id="fav-err" class="form-error" hidden></div>
        <form id="fav-add" class="form-grid-2">
          <input id="fav-model" class="input mono" type="text" required placeholder="模型 ID（如 deepseek-reasoner）" />
          <div style="display:flex;gap:6px">
            <input id="fav-alias" class="input" type="text" required placeholder="短别名（如 R1）" />
            <button type="submit" class="btn btn-primary btn-sm">收藏</button>
          </div>
        </form>
        <div class="candidate-list">
          ${
            Object.entries(favs)
              .map(
                ([m, al]) => `<div class="candidate-row" style="padding:8px 12px">
                  <div><strong>${escapeHtml(al)}</strong> <span class="mono" style="font-size:11px;color:var(--text-muted)">${escapeHtml(
                    m,
                  )}</span></div>
                  <button type="button" class="btn btn-ghost btn-xs" data-unfav="${escapeHtml(m)}">移除</button>
                </div>`,
              )
              .join('') || '<div class="candidate-row" style="color:var(--text-muted);font-size:12px">暂无收藏模型</div>'
          }
        </div>
      </div>
      <div class="modal-foot">
        <span></span>
        <button type="button" class="btn btn-primary" data-close-modal>完成</button>
      </div>
      `,
      (dialog) => {
        dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
        dialog.querySelector('#fav-add').onsubmit = async (e) => {
          e.preventDefault();
          const m = dialog.querySelector('#fav-model').value.trim();
          const al = dialog.querySelector('#fav-alias').value.trim();
          try {
            favs = (await api.patchAgentFavorite(agent.id, m, al)).favorites || {};
            await loadAgentModels([agent.id]);
            renderModal();
            if (state.view === 'hub') renderHub();
            hooks.onCatalogChanged();
          } catch (err) {
            const box = dialog.querySelector('#fav-err');
            box.textContent = err.message;
            box.hidden = false;
          }
        };
        dialog.querySelectorAll('[data-unfav]').forEach((b) => {
          b.onclick = async () => {
            try {
              favs = (await api.patchAgentFavorite(agent.id, b.dataset.unfav, null)).favorites || {};
              await loadAgentModels([agent.id]);
              renderModal();
              if (state.view === 'hub') renderHub();
              hooks.onCatalogChanged();
            } catch (err) {
              toast(err.message);
            }
          };
        });
      },
    );
  };
  renderModal();
}
