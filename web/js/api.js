'use strict';

async function request(path, { method = 'GET', body, timeout = 20000 } = {}) {
  const init = {
    method,
    cache: 'no-store',
    signal: timeout ? AbortSignal.timeout(timeout) : undefined,
  };
  if (method === 'POST' || method === 'PUT' || method === 'PATCH') {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(body === undefined ? {} : body);
  } else if (method === 'DELETE' && body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(body);
  }
  return fetchJson(path, init);
}

async function fetchJson(path, init) {
  let res;
  try {
    res = await fetch(path, init);
  } catch (error) {
    if (error.name === 'TimeoutError') throw new Error('本地服务响应超时，请稍后重试');
    if (error instanceof TypeError) throw new Error('连接不到本地工作台，请确认服务已启动');
    throw error;
  }
  let data = {};
  try {
    data = await res.json();
  } catch {
    if (res.ok) throw new Error('服务响应不完整，请重试');
  }
  if (!res.ok) {
    const fallback = `请求失败（${res.status}）`;
    const msg = data?.error?.message || data?.detail || data?.error || fallback;
    const err = new Error(typeof msg === 'string' ? msg : fallback);
    err.status = res.status;
    throw err;
  }
  return data;
}

// Messages and persisted controls return a durable event id. A seat list
// or a pause during handoff can instead have a dedicated response.
async function sendMessage(path, body, allowControls = false) {
  const result = await request(path, { method: 'POST', body });
  const text = allowControls && !body.targets?.length && !body.attachment_ids?.length && body.mode !== 'note'
    ? body.text?.trim() : '';
  if (text === '聊天列表' && result && !Array.isArray(result) && Object.keys(result).length &&
      Object.values(result).every(v => Array.isArray(v?.sessions))) return result;
  if (result?.error || result?.ok === false) {
    throw new Error(result.error?.message || (typeof result.error === 'string' && result.error) || '服务未确认消息回执');
  }
  if (result?.ok === true && Number.isSafeInteger(result.seq) && result.seq > 0) return result;
  if (text === '暂停' || text === '停止') {
    if (typeof result?.pause_state === 'string' && result.pause_state.trim()) return result;
    if (result?.accepted === true && result.action === 'pause' && Number.isSafeInteger(result.id) && result.id > 0) return result;
  }
  throw new Error('消息回执不完整，请重试');
}

/**
 * Fetch-based SSE reader supporting all named `event:` frames and clean AbortController teardown.
 */
export function openSseStream(url, { onEvent, onState } = {}) {
  let controller = null;
  let closed = false;
  const [base, query] = url.split('?');
  const params = new URLSearchParams(query);
  let lastId = Number(params.get('after')) || 0;
  let cancelRetry;

  async function loop() {
    let backoff = 800;
    while (!closed) {
      controller = new AbortController();
      // The server emits a heartbeat every 12s even on idle chats. Only abort
      // this subscription, never the agent or a pending message submission.
      let silentTicks = 0;
      const watchdog = setInterval(() => {
        if (++silentTicks >= 3) controller.abort();
      }, 12000);
      try {
        onState?.('connecting');
        params.set('after', lastId);
        const res = await fetch(base + '?' + params, {
          cache: 'no-store',
          headers: { Accept: 'text/event-stream' },
          signal: controller.signal,
        });
        if (closed) break;
        if (!res.ok || !res.body || !/^text\/event-stream(?:\s*;|$)/i.test(res.headers.get('content-type') || '')) {
          throw new Error(`SSE ${res.status}`);
        }
        const connectedAt = Date.now();
        onState?.('live');

        const reader = res.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let buffer = '';

        while (!closed) {
          silentTicks = 0;
          const { value, done } = await reader.read();
          if (closed || done) break;
          if (Date.now() - connectedAt >= 5000) backoff = 800;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() || '';
          for (const frame of frames) {
            if (closed) break;
            if (!frame.trim() || frame.startsWith(':')) continue;
            let evType = 'message';
            let id = null;
            const dataLines = [];
            for (const line of frame.split(/\r?\n/)) {
              if (line.startsWith('id:')) id = line.slice(3).trim();
              else if (line.startsWith('event:')) evType = line.slice(6).trim();
              else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
            }
            if (dataLines.length) {
              const payload = JSON.parse(dataLines.join('\n'));
              if (evType === 'coordination_activity' && Number.isSafeInteger(payload.activity_id)) {
                params.set('activity', payload.activity_id);
              }
              onEvent?.(evType, payload);
              backoff = 800;
              if (id && /^\d+$/.test(id)) lastId = Math.max(lastId, Number(id));
              if (typeof payload.seq === 'number') lastId = Math.max(lastId, payload.seq);
            }
          }
        }
      } catch {
        controller.abort();
      } finally {
        clearInterval(watchdog);
      }
      if (closed) break;
      onState?.('reconnecting');
      if (closed) break;
      await new Promise(resolve => {
        const timer = setTimeout(resolve, backoff);
        cancelRetry = () => { clearTimeout(timer); resolve(); };
      });
      cancelRetry = null;
      backoff = Math.min(backoff * 1.6, 5000);
    }
    onState?.('closed');
  }

  void loop();

  return {
    updateCursor(seq) {
      if (typeof seq === 'number' && seq > lastId) lastId = seq;
    },
    close() {
      closed = true;
      cancelRetry?.();
      controller?.abort();
    },
  };
}

const enc = encodeURIComponent;

function qs(params = {}) {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== '') sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? '?' + s : '';
}

async function uploadBinary(path, blob, timeout = 120000) {
  return fetchJson(path, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': blob.type || 'application/octet-stream' },
    body: blob,
    signal: timeout ? AbortSignal.timeout(timeout) : undefined,
  });
}

async function sha256Hex(blob) {
  if (!globalThis.crypto?.subtle) return null;
  const buf = await blob.arrayBuffer();
  const hash = await crypto.subtle.digest('SHA-256', buf);
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * Chunked resumable downloader (<=256 KiB per request) using X-Next-Offset / X-EOF.
 */
export async function downloadChunkedFile(
  baseUrl,
  { expectedSize = null, expectedSha256 = null, startOffset = 0, chunks = [], onProgress, signal } = {},
) {
  let offset = startOffset;
  const parts = [...chunks];
  const sep = baseUrl.includes('?') ? '&' : '?';
  const LIMIT = 262144;

  try {
    for (;;) {
      const url = `${baseUrl}${sep}offset=${offset}&limit=${LIMIT}`;
      const res = await fetch(url, { cache: 'no-store', signal });
      if (!res.ok) {
        let msg = `下载失败（${res.status}）`;
        try {
          const j = await res.json();
          msg = j.error?.message || j.detail || j.error || msg;
        } catch {
          /* Binary or empty error body */
        }
        return { ok: false, status: res.status, error: msg, offset, chunks: parts };
      }
      const buf = new Uint8Array(await res.arrayBuffer());
      if (buf.byteLength) parts.push(buf);
      const nextHeader = res.headers.get('X-Next-Offset');
      const eof = res.headers.get('X-EOF') === 'true';
      offset = nextHeader != null && /^\d+$/.test(nextHeader) ? Number(nextHeader) : offset + buf.byteLength;
      onProgress?.({
        loaded: offset,
        total: expectedSize,
        percent: expectedSize ? Math.min(100, Math.round((offset / expectedSize) * 100)) : eof ? 100 : null,
      });
      if (eof || (buf.byteLength === 0 && nextHeader == null)) break;
    }

    const blob = new Blob(parts, { type: 'application/octet-stream' });
    if (typeof expectedSize === 'number' && blob.size !== expectedSize) {
      return {
        ok: false,
        status: 410,
        error: `文件字节数不符（期望 ${expectedSize}，实际 ${blob.size}）`,
        offset,
        chunks: parts,
      };
    }
    let actualSha = null;
    let verified = false;
    if (expectedSha256) {
      actualSha = await sha256Hex(blob);
      if (actualSha && actualSha.toLowerCase() !== expectedSha256.toLowerCase()) {
        return {
          ok: false,
          status: 410,
          error: '文件 SHA-256 校验不符，原件可能已损坏或变更',
          offset,
          chunks: parts,
        };
      }
      verified = Boolean(actualSha);
    }
    return { ok: true, blob, size: blob.size, sha256: actualSha || expectedSha256, verified };
  } catch (err) {
    return {
      ok: false,
      status: err?.name === 'AbortError' ? 0 : 500,
      error: err?.name === 'AbortError' ? '已取消下载' : err?.message || '网络中断，可继续下载',
      offset,
      chunks: parts,
    };
  }
}

export async function uploadDraftFiles(cid, files, getAttachments, saveAttachments, warn) {
  for (const file of files) {
    if (getAttachments().length >= 16) {
      warn('单条消息最多附带 16 个不同文件');
      break;
    }
    try {
      const uploaded = await api.uploadChatAttachment(cid, file);
      // The user may have edited attachments or opened another chat while this uploaded.
      const current = getAttachments();
      if (current.some(x => x.id === uploaded.id)) continue;
      if (current.length >= 16) {
        warn('单条消息最多附带 16 个不同文件');
        break;
      }
      saveAttachments([...current, {
        id: uploaded.id,
        name: uploaded.name || file.name,
        size: uploaded.size ?? uploaded.size_bytes ?? file.size,
        mime: uploaded.mime || file.type,
      }]);
    } catch (err) {
      warn(`上传 ${file.name} 失败：${err.message}`);
    }
  }
}

export const api = {
  // Projects
  sidebar: () => request('/api/sidebar'),
  listProjects: () => request('/api/projects'),
  codingConvention: () => request('/api/coding-convention'),
  saveFolder: (id, body) => request('/api/sidebar-folders' + (id ? '/' + enc(id) : ''), {
    method: id ? 'PATCH' : 'POST', body,
  }),
  moveEntry: (kind, id, folder_id) =>
    request(`/api/${kind}/${enc(id)}/folder`, { method: 'PATCH', body: { folder_id } }),
  deleteEntry: (kind, id) => request(`/api/${kind}/${enc(id)}`, { method: 'DELETE', timeout: 0 }),
  getProject: (pid) => request(`/api/projects/${enc(pid)}`),
  pickFolder: (purpose, path = '') =>
    request('/api/project-folders/pick', { method: 'POST', body: { purpose, path }, timeout: 0 }),
  openProject: (payload) => request('/api/projects/open', { method: 'POST', body: payload, timeout: 90000 }),
  activateProject: (pid) => request(`/api/projects/${enc(pid)}/activate`, { method: 'POST', timeout: 45000 }),
  createProject: (payload) => request('/api/projects', { method: 'POST', body: payload, timeout: 90000 }),
  updateProject: (pid, payload) =>
    request(`/api/projects/${enc(pid)}`, { method: 'PATCH', body: payload, timeout: 45000 }),
  getProjectNativeSessions: (pid) => request(`/api/projects/${enc(pid)}/native-sessions`),
  getProjectAgent: (pid, aid) => request(`/api/projects/${enc(pid)}/agents/${enc(aid)}`),
  patchProjectAgent: (pid, aid, patch) =>
    request(`/api/projects/${enc(pid)}/agents/${enc(aid)}`, { method: 'PATCH', body: patch }),

  // Chats
  listChats: (pid) => request(`/api/projects/${enc(pid)}/chats`),
  getChatDefaults: () => request('/api/chat-defaults'),
  saveChatDefaults: (chatId) => request('/api/chat-defaults', { method: 'POST', body: { chat_id: chatId } }),
  resetChatDefaults: () => request('/api/chat-defaults', { method: 'DELETE' }),
  createChat: (pid, title, options = {}) =>
    request(`/api/projects/${enc(pid)}/chats`, { method: 'POST', body: { ...options, title }, timeout: 0 }),
  getChat: (cid) => request(`/api/chats/${enc(cid)}`),
  chatView: (cid, after = 0, { limit, before, include } = {}) =>
    request(`/api/chats/${enc(cid)}/view${qs({ after, limit, before, include, compact:limit || before ? 1 : undefined })}`),
  runActivity: (cid, runId) => request(`/api/chats/${enc(cid)}/runs/${enc(runId)}/activity`),
  postMessage: (cid, payload) => sendMessage(`/api/chats/${enc(cid)}/messages`, payload, true),
  async withdrawSupplement(cid, seq, workflowId) {
    const result = await request(`/api/chats/${enc(cid)}/events/${enc(seq)}/withdraw`, {
      method:'POST', body:workflowId ? {workflow_run_id:workflowId} : {},
    });
    if (!result?.ok || result.seq !== seq || !result.withdrawn) throw new Error('服务未确认撤回，请刷新后核对');
    return result;
  },

  // Discussion & Execution
  getDiscussion: (cid) => request(`/api/chats/${enc(cid)}/discussion`),
  patchDiscussion: (cid, patch) => request(`/api/chats/${enc(cid)}/discussion`, { method: 'PATCH', body: patch }),
  getProposals: (cid) => request(`/api/chats/${enc(cid)}/proposals`),
  triggers: (cid, method = 'GET', id = '', body) =>
    request(`/api/chats/${enc(cid)}/triggers` + (id ? '/' + enc(id) : ''), { method, body }),
  coordination: (cid, body) => request(`/api/chats/${enc(cid)}/coordination`, body ? {method:'POST', body} : {}),
  setReminder: (cid, key, enabled) => request(`/api/chats/${enc(cid)}/triggers/presets/${enc(key)}`, {method:'PATCH', body:{enabled}}),
  completionReports: (cid, id) => request(`/api/chats/${enc(cid)}/completion-reports` + (id ? '/' + enc(id) : '')),
  getPlanHistory: (cid) => request(`/api/chats/${enc(cid)}/plan-history`),
  getPlanDetail: (cid, id) => request(`/api/chats/${enc(cid)}/plan-history/${enc(id)}`),
  approveProposal: (cid, version, payload = {}) =>
    request(`/api/chats/${enc(cid)}/proposals/${version}/approve`, { method: 'POST', body: payload }),
  rejectProposal: (cid, version, payload) =>
    request(`/api/chats/${enc(cid)}/proposals/${version}/reject`, { method: 'POST', body: payload }),
  getStageActions: (cid) => request(`/api/chats/${enc(cid)}/stage-actions`),
  setAttention: (cid, key, ignored) =>
    request(`/api/chats/${enc(cid)}/attention`, { method: 'POST', body: { key, ignored } }),
  getExecutionTrace: (cid) => request(`/api/chats/${enc(cid)}/execution/trace`),
  pauseChat: (cid) => request(`/api/chats/${enc(cid)}/pause`, { method: 'POST', body: {} }),
  advanceStage: (cid, payload) => request(`/api/chats/${enc(cid)}/advance`, { method: 'POST', body: payload }),
  requestAlignment: (cid, payload) => request(`/api/chats/${enc(cid)}/alignment`, { method: 'POST', body: payload }),
  getSkills: (cid) => request(`/api/chats/${enc(cid)}/skills`),
  listGlobalSkills: () => request('/api/skills'),
  importSkill: (payload) => request('/api/skills/import', { method: 'POST', body: payload }),
  importSkillArchive: (file, slug) =>
    uploadBinary('/api/skills/import' + qs({ name: file.name, slug }), file.slice(0, file.size, 'application/zip')),
  answerQuestion: (cid, seat, seq, payload) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/questions/${seq}/answer`, {
      method: 'POST',
      body: payload,
    }),
  nativePermissions: (cid, seat) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/native-permissions`),
  patchNativePermissions: (cid, seat, patch) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/native-permissions`, { method: 'PATCH', body: patch }),
  openNativeSettings: (cid, seat) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/native-settings`, { method: 'POST', body: {} }),
  startExecution: (cid) => request(`/api/chats/${enc(cid)}/execution/start`, { method: 'POST', body: {} }),
  reviseExecution: (cid) => request(`/api/chats/${enc(cid)}/execution/revise`, { method: 'POST', body: {} }),
  mergeExecution: (cid) => request(`/api/chats/${enc(cid)}/execution/merge`, { method: 'POST', body: {} }),
  publishPrivateEvent: (cid, seq) =>
    request(`/api/chats/${enc(cid)}/events/${seq}/publish`, { method: 'POST', body: {} }),
  forwardEvent: (cid, seq, payload) =>
    request(`/api/chats/${enc(cid)}/events/${seq}/forward`, { method: 'POST', body: payload }),

  // Workspace File Browser & Preview
  listChatFiles: (cid, { path = '.', q = '', run_id } = {}) =>
    request(`/api/chats/${enc(cid)}/files${qs({ path, q, run_id })}`),
  getChatFile: (cid, { path, run_id, start_line } = {}) =>
    request(`/api/chats/${enc(cid)}/file${qs({ path, run_id, start_line })}`),
  chatFileDataUrl: (cid, { path, run_id } = {}) => `/api/chats/${enc(cid)}/file/data${qs({ path, run_id })}`,
  openChatFile: (cid, payload) => request(`/api/chats/${enc(cid)}/file/open`, { method: 'POST', body: payload }),

  // Workbench File Library & Project Files / Seat Access
  getLibraryRoot: () => request('/api/file-library/root'),
  setLibraryRoot: (path) => request('/api/file-library/root', { method: 'PATCH', body: { path } }),
  getLibraryTree: ({ path = '', root } = {}) => request(`/api/file-library/tree${qs({ path, root })}`),
  listProjectLibraryFiles: (pid, page = 1) =>
    request(`/api/projects/${enc(pid)}/file-library/files${qs({ page })}`),
  uploadProjectLibraryFile: (pid, file, { name, folder = '' } = {}) =>
    uploadBinary(`/api/projects/${enc(pid)}/file-library/files${qs({ name: name || file.name || 'file', folder })}`, file),
  projectLibraryFileUrl: (pid, fid) => `/api/projects/${enc(pid)}/file-library/files/${enc(fid)}`,
  getProjectLibraryAccess: (pid) => request(`/api/projects/${enc(pid)}/file-library/access`),
  patchProjectLibraryAccess: (pid, payload) =>
    request(`/api/projects/${enc(pid)}/file-library/access`, { method: 'PATCH', body: payload }),

  // Chat Attachments
  uploadChatAttachment: async (cid, file, { name, folder = '' } = {}) => {
    const data = await uploadBinary(`/api/chats/${enc(cid)}/attachments${qs({ name: name || file.name || 'file', folder })}`, file);
    if (!data?.id) throw new Error('上传响应缺少文件编号，请重试');
    return data;
  },
  snapshotChatFile: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/attachments/from-file`, { method: 'POST', body: payload }),
  deleteChatAttachment: (cid, aid) => request(`/api/chats/${enc(cid)}/attachments/${enc(aid)}`, { method: 'DELETE' }),
  chatAttachmentUrl: (cid, aid, { event_id, participant } = {}) =>
    `/api/chats/${enc(cid)}/attachments/${enc(aid)}${qs({ event_id, participant })}`,

  // Dynamic Seats & Per-Agent Controls
  listParticipants: (cid) => request(`/api/chats/${enc(cid)}/participants`),
  getParticipantModels: (cid, seat) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/models`),
  addParticipant: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/participants`, { method: 'POST', body: payload }),
  patchParticipant: (cid, seat, patch) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}`, { method: 'PATCH', body: patch }),
  removeParticipant: (cid, seat) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}`, { method: 'DELETE' }),
  participantAction: (cid, seat, action, payload = {}) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/${action}`, { method: 'POST', body: payload }),
  sendParticipantCommand: (cid, seat, payload) =>
    sendMessage(`/api/chats/${enc(cid)}/participants/${enc(seat)}/command`, payload),
  getParticipantPrivate: (cid, seat) => request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/private?compact=1`),
  fetchParticipantSessions: (cid, seat) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/sessions`),
  mutateParticipantSession: (cid, seat, payload) =>
    request(`/api/chats/${enc(cid)}/participants/${enc(seat)}/sessions`, { method: 'POST', body: payload }),
  mutateChatSessions: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/sessions`, { method: 'POST', body: payload }),

  // Legacy scoped core member patch (still supported)
  patchMember: (scope, id, runner, patch) =>
    request(`/api/${scope}/${enc(id)}/members/${enc(runner)}`, { method: 'PATCH', body: patch }),

  // Providers
  listProviders: () => request('/api/providers'),
  createProvider: (payload) => request('/api/providers', { method: 'POST', body: payload }),
  updateProvider: (pid, payload) => request(`/api/providers/${enc(pid)}`, { method: 'PATCH', body: payload }),
  deleteProvider: (pid) => request(`/api/providers/${enc(pid)}`, { method: 'DELETE' }),
  testProvider: (pid) => request(`/api/providers/${enc(pid)}/test`, { method: 'POST', body: {}, timeout: 30000 }),

  // Auth Accounts
  listAccounts: () => request('/api/accounts'),
  accountQuota: (aid) => request('/api/accounts/' + enc(aid) + '/quota', { timeout: 30000 }),
  createAccount: (payload) => request('/api/accounts', { method: 'POST', body: payload }),
  accountLogin: (aid, methodId) => request(`/api/accounts/${enc(aid)}/login`, { method: 'POST', body: methodId ? {method_id:methodId} : {}, timeout: 60000 }),
  loginAttempt: (id, body) => request(`/api/login-attempts/${enc(id)}`, body ? {method:'POST', body} : {}),
  accountCheck: (aid) => request(`/api/accounts/${enc(aid)}/check`, { method: 'POST', body: {}, timeout: 60000 }),

  // Agents & Discovery
  workbenchVersion: () => request('/api/workbench-update', { timeout: 4000 }),
  checkWorkbench: () => request('/api/workbench-update/check', { method: 'POST', body: {} }),
  updateWorkbench: version => request('/api/workbench-update/apply', { method: 'POST', body: { version }, timeout: 300000 }),
  listClientReleases: () => request('/api/client-releases'),
  checkClientReleases: (ids) => request('/api/client-releases/check', { method: 'POST', body: { ids }, timeout: 60000 }),
  listAgents: () => request('/api/agents'),
  getAgent: (aid) => request(`/api/agents/${enc(aid)}`),
  createAgent: (payload) => request('/api/agents', { method: 'POST', body: payload }),
  updateAgent: (aid, payload) => request(`/api/agents/${enc(aid)}`, { method: 'PATCH', body: payload }),
  discoverAgents: (arg = null) => {
    const body =
      arg && typeof arg === 'object'
        ? Object.fromEntries(Object.entries(arg).filter(([, v]) => v !== undefined && v !== null && v !== ''))
        : arg
          ? { project_id: arg }
          : {};
    return request('/api/agents/discover', { method: 'POST', body, timeout: 45000 });
  },
  verifyDiscoveredAgent: (payload) =>
    request('/api/agents/discover/verify', {
      method: 'POST',
      body: Object.fromEntries(Object.entries(payload || {}).filter(([, v]) => v !== undefined && v !== null && v !== '')),
      timeout: 30000,
    }),
  importAgent: (payload) => request('/api/agents/import', { method: 'POST', body: payload }),
  getAgentModels: (aid) => request(`/api/agents/${enc(aid)}/models`),
  refreshAgentModels: (aid) => request(`/api/agents/${enc(aid)}/models/refresh`, { method: 'POST', body: {}, timeout: 40000 }),
  getAgentCapabilities: (aid) => request(`/api/agents/${enc(aid)}/capabilities`),
  getAgentFavorites: (aid) => request(`/api/agents/${enc(aid)}/favorites`),
  patchAgentFavorite: (aid, model, alias) =>
    request(`/api/agents/${enc(aid)}/favorites`, { method: 'PATCH', body: { model, alias } }),

  // Native Quick Login & Gemini Connection
  agentLogin: (aid, start = false, methodId) =>
    request(`/api/agents/${enc(aid)}/login`, { method: start ? 'POST' : 'GET', body: start ? { method_id: methodId } : undefined, timeout: 60000 }),
  checkAgentCli: (runner) =>
    request(`/api/agents/${enc(runner)}/check`, { method: 'POST', body: {}, timeout: 60000 }),
  cancelAgentLogin: (aid) =>
    request(`/api/agents/${enc(aid)}/login/cancel`, { method: 'POST', body: {}, timeout: 30000 }),
  setGeminiKey: (key) =>
    request('/api/agents/gemini/api-key', { method: 'POST', body: { api_key: key }, timeout: 30000 }),
  setGeminiConnection: (mode) =>
    request('/api/agents/gemini/connection', { method: 'POST', body: { mode }, timeout: 45000 }),

  // Runs
  getRun: (runId) => request(`/api/runs/${enc(runId)}`),

  // Editable UML Workflows & Canvas
  listWorkflows: ({ scope, project_id } = {}) =>
    request(`/api/workflows${qs({ scope, project_id })}`),
  getWorkflowTemplate: (id) => request(`/api/workflows/${enc(id)}`),
  createWorkflowTemplate: (payload) =>
    request('/api/workflows', { method: 'POST', body: payload }),
  updateWorkflowTemplate: (id, payload) =>
    request(`/api/workflows/${enc(id)}`, { method: 'PUT', body: payload }),
  deleteWorkflowTemplate: (id) =>
    request(`/api/workflows/${enc(id)}`, { method: 'DELETE' }),
  applyWorkflowTemplate: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/workflow/apply`, { method: 'POST', body: payload }),
  listWorkflowModules: () => request('/api/workflow-modules'),
  createWorkflowModule: (payload) =>
    request('/api/workflow-modules', { method: 'POST', body: payload }),
  saveWorkflowModule: (id, payload) =>
    request(`/api/workflow-modules/${enc(id)}`, { method: 'PUT', body: payload }),
  deleteWorkflowModule: (id) =>
    request(`/api/workflow-modules/${enc(id)}`, { method: 'DELETE' }),
  getProjectWorkflowPolicy: (pid) => request(`/api/projects/${enc(pid)}/workflow-policy`),
  saveProjectWorkflowPolicy: (pid, payload) =>
    request(`/api/projects/${enc(pid)}/workflow-policy`, { method: 'PUT', body: payload }),
  getAgentWorkflowPolicy: (aid) => request(`/api/agents/${enc(aid)}/workflow-policy`),
  saveAgentWorkflowPolicy: (aid, payload) =>
    request(`/api/agents/${enc(aid)}/workflow-policy`, { method: 'PUT', body: payload }),
  getWorkflowDraft: (cid) => request(`/api/chats/${enc(cid)}/workflow`),
  saveWorkflowDraft: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/workflow`, { method: 'PUT', body: payload }),
  validateWorkflow: (cid, payload = {}) =>
    request(`/api/chats/${enc(cid)}/workflow/validate`, { method: 'POST', body: payload }),
  listWorkflowRuns: (cid) => request(`/api/chats/${enc(cid)}/workflow/runs`),
  startWorkflowRun: (cid, payload) =>
    request(`/api/chats/${enc(cid)}/workflow/runs`, { method: 'POST', body: payload }),
  getWorkflowRun: (cid, wid) => request(`/api/chats/${enc(cid)}/workflow/runs/${enc(wid)}`),
  setWorkflowRoleCard: (cid, wid, payload) =>
    request(`/api/chats/${enc(cid)}/workflow/runs/${enc(wid)}/role-card`, { method: 'PUT', body: payload }),
  workflowRunAction: (cid, wid, payload) =>
    request(`/api/chats/${enc(cid)}/workflow/runs/${enc(wid)}/actions`, { method: 'POST', body: payload }),
};
