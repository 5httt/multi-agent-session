import { mountWorkbenchUpdate } from './self_update.js';
import { api } from './api.js';
import { escapeHtml as esc } from './markdown.js';
import { actorBadgeHtml, copyText } from './state.js';

const statuses = {
  unchecked: ['待检查', ''], update: ['有更新', 'blue'], current: ['已是最新', 'ready'],
  newer: ['本机较新', ''], unknown: ['版本未知', ''], not_installed: ['未安装', ''],
  unavailable: ['检查失败', 'err'], manual: ['官网查看', ''], checking: ['检查中…', 'blue'],
};

function safeLink(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? esc(url.href) : '';
  } catch { return ''; }
}

function releaseRow(item, selected, opened, busy) {
  const { id, name, path, installed, version, latest, detail, install_command: command } = item;
  const key = esc(id);
  const client = id === 'codex' ? 'gpt' : id === 'antigravity' ? 'gemini' : id;
  const status = busy.has(id) ? 'checking' : item.status;
  const [label, tone] = statuses[status] || statuses.unknown;
  const official = safeLink(item.official_url);
  const file = safeLink(item.download_url);
  const expanded = opened.has(id);
  const action = file ? item.download_label || '下载' : '官网下载';
  return `<div class="release-row" data-release="${key}">
    <div class="release-grid">
      <div class="card-actor">
        <input type="checkbox" data-release-select="${key}" aria-label="选择 ${esc(name)}" ${selected.has(id) ? 'checked' : ''}>
        <button type="button" class="release-title card-actor" data-release-details="${key}" aria-expanded="${expanded}"
          title="查看 ${esc(name)} 的安装信息">
          ${actorBadgeHtml({id:client, display_tag:name}, 'xs')}<strong>${esc(name)}</strong>
        </button>
      </div>
      <span class="release-version" data-label="本机">${esc(version || (installed ? '已安装' : '未检测到'))}</span>
      <span class="release-version" data-label="官方版">${esc(latest || '—')}</span>
      <span class="sync-badge ${tone}">${esc(label)}</span>
      <div class="seat-action-bar">
        <button class="btn btn-ghost btn-xs" type="button" data-release-check="${key}" aria-label="检查 ${esc(name)} 版本"
          ${busy.size ? 'disabled' : ''}>检查版本</button>
        ${file || official ? `<a class="btn btn-xs ${status === 'update' ? 'btn-primary' : 'btn-secondary'}"
          data-release-download="${key}" href="${file || official}" ${file ? 'download' : ''}
          target="_blank" rel="noopener noreferrer" aria-label="${esc(name)} · ${esc(action)}">${esc(action)}</a>` : ''}
      </div>
    </div>
    ${item.node_requirement && (expanded || id === 'dsh') ? `<div class="release-note">官方版本需要 Node.js <code>${esc(item.node_requirement)}</code></div>` : ''}
    ${detail && (expanded || status === 'unavailable') ? `<div class="release-note">${esc(detail)}</div>` : ''}
    ${expanded ? `<div class="release-info">
      ${path ? `<div>本机路径 <code>${esc(path)}</code></div>` : ''}
      ${command ? `<div>安装命令 <code>${esc(command)}</code>
        <button type="button" class="btn btn-xs btn-secondary" data-release-copy="${key}">复制命令</button></div>` : ''}
      ${official ? `<a class="link-btn" href="${official}" target="_blank" rel="noopener noreferrer">官方安装说明 ↗</a>` : ''}
    </div>` : ''}
  </div>`;
}

// A tab visit owns its requests. Re-entering creates a fresh root, so a response
// from a previous visit cannot replace the new content.
export function mountClientDownloads(body, scan) {
  body.innerHTML = '<section class="hub-wrap wb-update"></section><section class="hub-wrap releases"></section>';
  const updates = body.querySelector('.wb-update');
  if (updates?.classList) void mountWorkbenchUpdate(updates);
  const root = body.querySelector('.releases');
  let clients = [], revision = 0, error = '', loading = false;
  const busy = new Set(), selected = new Set(), opened = new Set();

  function render() {
    const ids = clients.map(c => c.id);
    const batchLabel = busy.size ? `正在检查 ${busy.size} 项…` : selected.size ? `检查所选（${selected.size}）` : '检查全部';
    const updates = clients.filter(c => c.status === 'update').length;
    root.innerHTML = `<div class="hub-sec-head">
      <h2 aria-live="polite">客户端 ${clients.length ? `· ${clients.filter(c => c.installed).length} / ${clients.length} 已安装` : ''}
        ${updates ? `· ${updates} 个可更新` : ''}</h2>
      <div class="seat-action-bar">
        <button type="button" class="btn btn-sm btn-ghost" data-release-scan>安装后扫描</button>
        <button type="button" class="btn btn-sm btn-secondary" data-release-refresh ${loading ? 'disabled' : ''}>刷新本机</button>
        <button type="button" class="btn btn-sm btn-primary" data-release-batch
          ${loading || busy.size || !ids.length ? 'disabled' : ''}>${batchLabel}</button>
      </div>
    </div>
    ${error ? `<div role="alert" class="form-error">${esc(error)}</div>` : ''}
    ${loading ? '<div role="status">正在读取本机版本…</div>' : !ids.length ?
      (error ? '' : '<div>暂无可下载的客户端</div>') : `<div class="candidate-list">
        <div class="release-grid release-heading">
          <span>客户端 · 展开安装信息</span><span>本机版本</span><span>官方版本</span><span>状态</span><span>操作</span>
        </div>
        ${clients.map(item => releaseRow(item, selected, opened, busy)).join('')}
      </div>`}`;
  }

  async function load(ids) {
    if (ids && (busy.size || loading || !ids.length)) return;
    const current = ++revision;
    busy.clear();
    ids?.forEach(id => busy.add(id));
    loading = !ids;
    error = '';
    render();
    try {
      const result = ids ? await api.checkClientReleases(ids) : await api.listClientReleases();
      if (current !== revision || !root.isConnected) return;
      if (!Array.isArray(result.clients)) throw new Error('客户端列表读取失败');
      if (ids) {
        const checked = new Map(result.clients.map(item => [item.id, item]));
        clients = clients.map(item => busy.has(item.id) ? checked.get(item.id) || item : item);
        if (ids.some(id => !checked.has(id))) error = '部分客户端没有返回检查结果，请重试。';
      } else {
        clients = result.clients;
        for (const id of selected) if (!clients.some(item => item.id === id)) selected.delete(id);
      }
    } catch (err) {
      if (current !== revision || !root.isConnected) return;
      error = err.message;
    }
    busy.clear();
    loading = false;
    render();
  }

  root.onchange = ({target}) => {
    const id = target.dataset.releaseSelect;
    if (!id) return;
    if (target.checked) selected.add(id);
    else selected.delete(id);
    render();
    root.querySelector?.('[data-release-select="' + CSS.escape(id) + '"]')?.focus({preventScroll:true});
  };
  root.onclick = ({target}) => {
    const data = target.closest('button')?.dataset;
    if (!data) return;
    if ('releaseScan' in data) return scan();
    if ('releaseRefresh' in data) return load();
    if ('releaseBatch' in data) return load(selected.size ? [...selected] : clients.map(c => c.id));
    if (data.releaseCheck) return load([data.releaseCheck]);
    if (data.releaseCopy) return copyText(clients.find(c => c.id === data.releaseCopy).install_command);
    const id = data.releaseDetails;
    if (id) {
      if (opened.has(id)) opened.delete(id);
      else opened.add(id);
      render();
      root.querySelector?.('[data-release-details="' + CSS.escape(id) + '"]')?.focus({preventScroll:true});
    }
  };
  return load();
}
