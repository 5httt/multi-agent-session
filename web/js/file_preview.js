'use strict';

import { api } from './api.js';
import { escapeHtml } from './markdown.js';
import { $, formatBytes, state, storage, toast } from './state.js';

let hooks = {
  onSnapshotAttached: () => {},
};

const view = {
  open: false,
  mode: 'tree', // 'tree' | 'file'
  chatId: null,
  runId: null,
  dirPath: '.',
  query: '',
  treeData: null,
  filePath: '',
  fileData: null,
  lines: [],
  startLine: 1,
  nextLine: null,
  truncatedLines: new Set(),
  loading: false,
  error: '',
};

let loadSerial = 0;

export function initFilePreview(callbacks = {}) {
  hooks = { ...hooks, ...callbacks };
  initPreviewResize();
  $('btn-toggle-files')?.addEventListener('click', () => {
    if (view.open) closeFilePreview();
    else void openFileBrowser({ path: view.dirPath || '.', runId: null });
  });
}

function initPreviewResize() {
  const pane = $('file-preview-pane');
  const handle = $('fp-resize');
  const key = 'workbench.file-preview-width';
  const saved = Number(storage(key));
  if (Number.isFinite(saved) && saved >= 320) pane.style.setProperty('--fp-width', saved + 'px');
  const maxWidth = () => pane.parentElement.clientWidth - parseFloat(getComputedStyle(pane).getPropertyValue('--fp-reserve'));
  const resize = (width, limit) => {
    const next = Math.max(320, Math.min(Math.round(width), limit));
    pane.style.setProperty('--fp-width', next + 'px');
  };
  const save = () => storage(key, parseInt(pane.style.getPropertyValue('--fp-width'), 10));
  const reset = () => {
    pane.style.removeProperty('--fp-width');
    storage(key, '');
  };

  let drag = null;
  handle.onpointerdown = e => {
    if (e.button !== 0 || drag) return;
    drag = {id: e.pointerId, x: e.clientX, width: pane.offsetWidth, limit: maxWidth()};
    handle.setPointerCapture(e.pointerId);
    handle.classList.add('dragging');
  };
  handle.onpointermove = e => {
    if (drag?.id === e.pointerId) resize(drag.width + drag.x - e.clientX, drag.limit);
  };
  handle.onlostpointercapture = e => {
    if (drag?.id !== e.pointerId) return;
    drag = null;
    handle.classList.remove('dragging');
    save();
  };
  handle.ondblclick = reset;
  handle.onkeydown = e => {
    if (e.key === 'Enter') return reset();
    const width = pane.offsetWidth;
    const max = maxWidth();
    const sizes = {ArrowLeft: width + 24, ArrowRight: width - 24, Home: 320, End: max};
    if (!Object.hasOwn(sizes, e.key)) return;
    e.preventDefault();
    resize(sizes[e.key], max);
    save();
  };
  const observer = new ResizeObserver(() => {
    if (!pane.offsetWidth) return;
    const max = maxWidth();
    handle.setAttribute('aria-valuemin', Math.min(320, max));
    handle.setAttribute('aria-valuemax', max);
    handle.setAttribute('aria-valuenow', pane.offsetWidth);
    handle.setAttribute('aria-valuetext', pane.offsetWidth + ' 像素');
  });
  observer.observe(pane);
  observer.observe(pane.parentElement);
}

export function isFilePreviewOpen() {
  return view.open;
}

export function closeFilePreview() {
  view.open = false;
  const pane = $('file-preview-pane');
  if (pane) pane.hidden = true;
  $('btn-toggle-files')?.classList.remove('active');
}

export function resetFilePreviewForChat(cid) {
  if (view.chatId !== cid) {
    view.chatId = cid;
    view.runId = null;
    view.dirPath = '.';
    view.query = '';
    view.treeData = null;
    view.filePath = '';
    view.fileData = null;
    view.lines = [];
    view.error = '';
    if (view.open && cid) void openFileBrowser({ path: '.', runId: null });
    else if (!cid) closeFilePreview();
  }
}

function showPane() {
  view.open = true;
  const pane = $('file-preview-pane');
  if (pane) pane.hidden = false;
  $('btn-toggle-files')?.classList.add('active');
}

export async function openFileBrowser({ path = '.', q = '', runId = null } = {}) {
  const cid = state.activeChatId;
  if (!cid) {
    toast('请先打开一个项目群聊');
    return;
  }
  showPane();
  view.chatId = cid;
  view.mode = 'tree';
  view.dirPath = path || '.';
  view.query = q || '';
  view.runId = runId || null;
  view.loading = true;
  view.error = '';
  const serial = ++loadSerial;
  renderFilePane();

  try {
    const res = await api.listChatFiles(cid, {
      path: view.dirPath,
      q: view.query,
      run_id: view.runId || undefined,
    });
    if (serial !== loadSerial || state.activeChatId !== cid) return;
    view.treeData = res;
    view.error = '';
  } catch (err) {
    if (serial !== loadSerial) return;
    view.treeData = null;
    view.error = err.message;
  } finally {
    if (serial === loadSerial) {
      view.loading = false;
      renderFilePane();
    }
  }
}

export async function openFilePreview({ path, runId = null, startLine = null } = {}) {
  const cid = state.activeChatId;
  if (!cid || !path) return;
  showPane();
  const isAppend = Boolean(startLine && view.filePath === path && view.runId === (runId || null) && view.fileData);
  view.chatId = cid;
  view.mode = 'file';
  view.filePath = path;
  view.runId = runId || null;
  view.loading = true;
  view.error = '';
  if (!isAppend) {
    view.fileData = null;
    view.lines = [];
    view.nextLine = null;
    view.truncatedLines = new Set();
  }
  const serial = ++loadSerial;
  renderFilePane(isAppend);

  try {
    const res = await api.getChatFile(cid, {
      path,
      run_id: view.runId || undefined,
      start_line: startLine || undefined,
    });
    if (serial !== loadSerial || state.activeChatId !== cid) return;
    view.fileData = res;
    if (res.kind === 'text') {
      const rawLines = String(res.text || '').split('\n');
      if (rawLines.length > 1 && rawLines[rawLines.length - 1] === '') rawLines.pop();
      const start = res.start_line || 1;
      const mapped = rawLines.map((content, idx) => ({ no: start + idx, content }));
      if (isAppend) {
        const existingNos = new Set(view.lines.map((l) => l.no));
        for (const row of mapped) {
          if (!existingNos.has(row.no)) view.lines.push(row);
        }
      } else {
        view.lines = mapped;
        view.startLine = start;
      }
      view.nextLine = res.next_line || null;
      for (const ln of res.truncated_lines || []) view.truncatedLines.add(ln);
    }
    view.error = '';
  } catch (err) {
    if (serial !== loadSerial) return;
    if (!isAppend) view.fileData = null;
    view.error = err.message;
  } finally {
    if (serial === loadSerial) {
      view.loading = false;
      renderFilePane(isAppend);
      if (!isAppend && view.fileData?.kind === 'text' && view.fileData.line > 1) {
        requestAnimationFrame(() => {
          const target = $('file-preview-pane')?.querySelector('.fp-line.hl');
          target?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        });
      }
    }
  }
}

function parentDir(rel) {
  if (!rel || rel === '.') return '.';
  const parts = rel.split('/').filter(Boolean);
  parts.pop();
  return parts.length ? parts.join('/') : '.';
}

function renderTreeBody() {
  if (view.loading && !view.treeData) {
    return `<div class="fp-state">正在读取目录…</div>`;
  }
  if (view.error) {
    return `<div class="form-error" style="margin:12px">${escapeHtml(view.error)}</div>`;
  }
  const entries = view.treeData?.entries || [];
  const crumbs = view.dirPath && view.dirPath !== '.' ? view.dirPath.split('/').filter(Boolean) : [];
  const crumbHtml = `
    <div class="fp-crumbs">
      <button type="button" class="link-btn" data-fp-dir=".">根目录</button>
      ${crumbs
        .map((part, idx) => {
          const acc = crumbs.slice(0, idx + 1).join('/');
          return `<span class="crumb-sep">/</span><button type="button" class="link-btn" data-fp-dir="${escapeHtml(acc)}">${escapeHtml(
            part,
          )}</button>`;
        })
        .join('')}
    </div>
  `;
  const searchHtml = `
    <form class="fp-search" id="fp-search-form">
      <input type="text" class="input" id="fp-search-input" placeholder="在当前目录下按文件名搜索…" value="${escapeHtml(
        view.query,
      )}" />
      <button type="submit" class="btn btn-secondary btn-xs">搜索</button>
      ${view.query ? `<button type="button" class="btn btn-ghost btn-xs" id="fp-search-clear">清空</button>` : ''}
    </form>
  `;
  const listHtml = entries.length
    ? `<div class="fp-list">
        ${
          view.dirPath !== '.' && !view.query
            ? `<button type="button" class="fp-entry" data-fp-dir="${escapeHtml(parentDir(view.dirPath))}">
                <span class="fp-entry-icon">↩</span>
                <span class="fp-entry-name">返回上一级</span>
              </button>`
            : ''
        }
        ${entries
          .map((e) =>
            e.kind === 'directory'
              ? `<button type="button" class="fp-entry" data-fp-dir="${escapeHtml(e.path)}">
                  <span class="fp-entry-icon">📁</span>
                  <span class="fp-entry-name">${escapeHtml(e.name)}</span>
                </button>`
              : `<button type="button" class="fp-entry" data-fp-open="${escapeHtml(e.path)}">
                  <span class="fp-entry-icon">📄</span>
                  <span class="fp-entry-name mono">${escapeHtml(view.query ? e.path : e.name)}</span>
                </button>`,
          )
          .join('')}
        ${view.treeData?.truncated ? `<div class="fp-note">结果超过 300 项，已截断显示；请输入更精确的文件名搜索。</div>` : ''}
      </div>`
    : `<div class="fp-state">当前目录下没有匹配的文件。</div>`;

  return `${crumbHtml}${searchHtml}${listHtml}`;
}

function renderFileBody() {
  if (view.loading && !view.fileData) {
    return `<div class="fp-state">正在读取文件…</div>`;
  }
  if (view.error && !view.fileData) {
    return `<div class="form-error" style="margin:12px">${escapeHtml(view.error)}</div>`;
  }
  const f = view.fileData;
  if (!f) return '';

  const locLabel =
    f.line > 1 || f.end_line > f.line
      ? `L${f.line}${f.end_line > f.line ? `-L${f.end_line}` : ''}${f.column > 1 ? `:${f.column}` : ''}`
      : '';
  const openAnchor = f.line > 1 || f.column > 1 ? `${f.path}:${f.line}:${f.column}` : f.path;
  const wrap = storage('workbench.file-preview-wrap') === 'on';

  const metaBar = `
    <div class="fp-file-meta">
      <div class="fp-file-path mono" title="${escapeHtml(f.path)}">${escapeHtml(f.path)}</div>
      <div class="fp-file-tags">
        ${locLabel ? `<span class="pill round">${escapeHtml(locLabel)}</span>` : ''}
        <span class="pill">${escapeHtml(formatBytes(f.size))}</span>
        ${view.runId ? `<span class="pill directed">Run #${view.runId}</span>` : ''}
      </div>
      <div class="fp-file-actions">
        <button type="button" class="btn btn-secondary btn-xs" data-fp-sys="editor" data-fp-anchor="${escapeHtml(
          openAnchor,
        )}">编辑器打开</button>
        <button type="button" class="btn btn-ghost btn-xs" data-fp-sys="reveal" data-fp-anchor="${escapeHtml(
          f.path,
        )}">定位目录</button>
        <button type="button" class="btn btn-ghost btn-xs" data-fp-attach="${escapeHtml(f.path)}">固定为附件</button>
        ${f.kind === 'text' ? `<button type="button" class="btn btn-secondary btn-xs" id="fp-wrap"
          aria-pressed="${wrap}" title="只改变显示方式，不修改文件">自动换行</button>` : ''}
      </div>
    </div>
  `;

  if (f.kind === 'image') {
    const imgUrl = api.chatFileDataUrl(view.chatId, { path: f.path, run_id: view.runId || undefined });
    return `${metaBar}
      <div class="fp-img-wrap">
        <img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(f.path)}" />
      </div>`;
  }

  if (f.kind === 'binary') {
    return `${metaBar}
      <div class="fp-state">二进制文件（${escapeHtml(formatBytes(f.size))}），无法以纯文本预览。可点击「定位目录」在本地查看或「固定为附件」引用到群聊。</div>`;
  }

  // Plain-text rendering for source code & SVG (always escaped, never interpreted as HTML/SVG)
  const hasAnchor = f.line > 1 || f.end_line > f.line || /#L\d+|:\d+/.test(view.filePath);
  const rowsHtml = view.lines
    .map((row) => {
      const hl = hasAnchor && row.no >= f.line && row.no <= f.end_line;
      const trunc = view.truncatedLines.has(row.no);
      return `<div class="fp-line${hl ? ' hl' : ''}">
        <span class="fp-ln mono">${row.no}</span>
        <span class="fp-code mono">${escapeHtml(row.content)}${trunc ? ' …(行过长已截断)' : ''}</span>
      </div>`;
    })
    .join('');

  return `${metaBar}
    ${view.error ? `<div class="form-error" style="margin:6px 10px">${escapeHtml(view.error)}</div>` : ''}
    <div class="fp-code-wrap${wrap ? ' wrap' : ''}" tabindex="0" role="region" aria-label="文件内容">
      <div class="fp-lines">${rowsHtml || `<div class="fp-state">（空文件）</div>`}</div>
      ${
        view.nextLine
          ? `<div class="fp-more-wrap">
              <button type="button" class="btn btn-secondary btn-xs" id="fp-load-more" ${view.loading ? 'disabled' : ''}>${
                view.loading ? '加载中…' : `继续加载（第 ${view.nextLine} 行起）`
              }</button>
            </div>`
          : ''
      }
    </div>`;
}

function renderFilePane(keepPosition = false) {
  const pane = $('file-preview-pane');
  if (!pane || !view.open) return;
  const previous = keepPosition && pane.querySelector('.fp-code-wrap');
  const scroll = previous && {left: previous.scrollLeft, top: previous.scrollTop};

  $('fp-content').innerHTML = `
    <div class="fp-head">
      <div style="display:flex;align-items:center;gap:6px;min-width:0">
        ${
          view.mode === 'file'
            ? `<button type="button" class="btn btn-ghost btn-xs" id="fp-back-tree">← 目录</button>`
            : ''
        }
        <strong class="fp-title">${view.mode === 'file' ? '文件预览' : '项目文件'}</strong>
        ${view.runId ? `<span class="pill">Run #${view.runId}</span>` : ''}
      </div>
      <div style="display:flex;align-items:center;gap:4px">
        ${
          view.runId
            ? `<button type="button" class="btn btn-ghost btn-xs" id="fp-reset-root" title="切回项目主目录">主目录</button>`
            : ''
        }
        <button type="button" class="icon-btn" id="fp-close" title="关闭文件面板" aria-label="关闭文件面板">✕</button>
      </div>
    </div>
    <div class="fp-body">
      ${view.mode === 'file' ? renderFileBody() : renderTreeBody()}
    </div>
  `;

  if (scroll) pane.querySelector('.fp-code-wrap')?.scrollTo(scroll);
  pane.querySelector('#fp-close').onclick = closeFilePreview;
  $('fp-wrap')?.addEventListener('click', e => {
    const code = pane.querySelector('.fp-code-wrap');
    const {left, top} = code.getBoundingClientRect();
    const anchor = document.elementFromPoint(left + 16, top + 2)?.closest('.fp-line');
    const wrap = code.classList.toggle('wrap');
    e.currentTarget.setAttribute('aria-pressed', String(wrap));
    storage('workbench.file-preview-wrap', wrap ? 'on' : '');
    if (anchor) code.scrollTop += anchor.getBoundingClientRect().top - top - code.clientTop;
  });
  pane.querySelector('#fp-back-tree')?.addEventListener('click', () => {
    const dir = view.fileData?.path ? parentDir(view.fileData.path) : view.dirPath || '.';
    void openFileBrowser({ path: dir, runId: view.runId });
  });
  pane.querySelector('#fp-reset-root')?.addEventListener('click', () => {
    void openFileBrowser({ path: '.', runId: null });
  });
  pane.querySelectorAll('[data-fp-dir]').forEach((b) => {
    b.onclick = () => void openFileBrowser({ path: b.dataset.fpDir, q: '', runId: view.runId });
  });
  pane.querySelectorAll('[data-fp-open]').forEach((b) => {
    b.onclick = () => void openFilePreview({ path: b.dataset.fpOpen, runId: view.runId });
  });
  pane.querySelector('#fp-search-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const q = pane.querySelector('#fp-search-input')?.value.trim() || '';
    void openFileBrowser({ path: view.dirPath, q, runId: view.runId });
  });
  pane.querySelector('#fp-search-clear')?.addEventListener('click', () => {
    void openFileBrowser({ path: view.dirPath, q: '', runId: view.runId });
  });
  pane.querySelector('#fp-load-more')?.addEventListener('click', () => {
    if (view.nextLine) {
      void openFilePreview({ path: view.filePath, runId: view.runId, startLine: view.nextLine });
    }
  });
  pane.querySelectorAll('[data-fp-sys]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        await api.openChatFile(view.chatId, {
          path: b.dataset.fpAnchor,
          action: b.dataset.fpSys,
          run_id: view.runId || undefined,
        });
        toast(b.dataset.fpSys === 'editor' ? '已在编辑器中打开' : '已在资源管理器中定位');
      } catch (err) {
        toast(err.message);
      } finally {
        b.disabled = false;
      }
    };
  });
  pane.querySelectorAll('[data-fp-attach]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        const entry = await api.snapshotChatFile(view.chatId, {
          path: b.dataset.fpAttach,
          run_id: view.runId || undefined,
        });
        hooks.onSnapshotAttached(entry);
        toast(`已固定文件快照「${entry.name}」到当前消息附件`);
      } catch (err) {
        toast(err.message);
      } finally {
        b.disabled = false;
      }
    };
  });
}
