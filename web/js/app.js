'use strict';

import { checkWorkbenchOnStartup } from './self_update.js';
import { api, openSseStream, uploadDraftFiles } from './api.js';
import { activityEvent, clearMotion, initActivityMotion } from './activity_motion.js';
import { bindRulesField, openRulesEditor, renderRulesButton, rulesField } from './project_rules.js';
import { entriesByFolder, mergeChatEvents, sidebarCounts, sidebarResults, waitingApprovals } from './chat_sync.js';
import { initTimelineNav } from './timeline_nav.js';
import { closePlanHistory, openPlanHistory } from './plan_history.js';
import { closeCoordination, openCoordination, renderCoordinationBar } from './coordination.js';
import { contactDeliveries, mentionDeliveries, progressText, recipientMode } from './liaison.js';
import { closeTriggers } from './triggers.js';
import { closeReports, completionCard, checkCompletions, notifyCompletion, workflowTimeHtml } from './completion.js';
import { openNativePermissions, chooseNativePermissions } from './native_permissions.js';
import {
  initFilePreview,
  openFilePreview,
  resetFilePreviewForChat,
} from './file_preview.js';
import { openAttachmentPreviewModal, openForwardModal, openProjectLibraryModal } from './library.js';
import { escapeHtml, renderMarkdown } from './markdown.js';
import { clearRunActivity, isWorkerEvent, loadRunActivity, workerSteps, workerStepsHtml } from './worker_activity.js';
import {
  DIRECT_API_IMPORT,
  initHub,
  loadAgentModels,
  openAgentModal,
  openRegisteredAgent,
  openGeminiKeyModal,
  pollPendingLogins,
  refreshLoginView,
  refreshSourcesData,
  renderHub,
  renderRunnerDots,
  switchHubTab,
  updateNativeLogin,
} from './hub.js';
import {
  closePrivateDrawer,
  initInspector,
  openPrivateDrawer,
  openRunDetailModal,
  openSeatModal,
  refreshActiveSeatModels,
  refreshPrivateDrawer,
  renderInspector,
  activateProject,
  switchInspectorTab,
} from './inspector.js';
import {
  initCodeView,
  openCodeRun,
  patchCodePaneStream,
  renderCodeWorkspace,
  setWorkspaceMode,
  updateCodeModeBadge,
} from './code_view.js';
import {
  getActiveWorkflowRun,
  codeWorkflowOverview,
  refreshWorkflowRun,
  submitWorkflowAction,
  handleWorkflowFollowup,
  workflowPlaybackHtml,
  openWorkflowMergeReview,
  mergeCountdownHtml,
  initWorkflowCanvas,
  loadWorkflowForChat,
  onWorkflowSseEvent,
  renderWorkflowWorkspace,
  selectWorkflowDraft,
  resetWorkflowForChat,
  updateWorkflowModeBadge,
} from './workflow_canvas.js';
import {
  $,
  ACTIVE_RUN_STATUSES,
  BRAND,
  attachmentReceiptBadges,
  EFFORT_LABELS,
  PHASES,
  ROLES,
  runLabel,
  RUN_STATUS_LABELS,
  SCOPE_LABELS,
  STANCE_META,
  actorBadgeHtml,
  agentLabel,
  cleanStreamText,
  closeModal,
  copyText,
  formatBytes,
  formatTime,
  getActiveRuns,
  getParticipantById,
  chatTimelineEvents,
  DELIVERY_RECEIPTS,
  nativeApprovalHtml,
  parseToolEvent,
  supplementDeliveryIndex,
  supplementRecipients,
  supplementReceiptBadges,
  supplementWithdrawalButton,
  reviewDecisionButtonsHtml,
  showPausedRunControls,
  runActions,
  openModal,
  setDrawers,
  state,
  storage,
  summarizeToolEvents,
  toast,
  updateNotices,
  waitReasonHtml,
} from './state.js';

const draftEl = $('draft');
const scrollEl = $('scroll-view');
const timelineEl = $('timeline');
const jumpLatest = $('jump-latest');
const timelineNav = initTimelineNav($, atLatest, loadHistory);
const olderMessages = $('older-messages');
// First paint prioritizes the composer. Scrollback uses larger pages.
const firstPageLimit = 8, historyLimit = 30;
let historyJob;
olderMessages.onclick = () => void loadHistory();
scrollEl.addEventListener('scroll', () => {
  if (scrollEl.clientHeight && scrollEl.scrollTop < 100 && !atLatest() && !historyJob) void loadHistory();
}, {passive:true});

async function loadHistory({all = false, include} = {}) {
  const cid = state.activeChatId, serial = state.readSerial;
  if (historyJob) {
    if (!all && !include) return;
    await historyJob;
    if (state.readSerial !== serial) return;
  }
  const before = state.chatData?.history_before;
  if (!before || include >= before) return;
  olderMessages.disabled = true;
  const job = api.chatView(cid, 0, {before, limit:all ? undefined : historyLimit, include})
    .then(page => {
      const data = state.chatData;
      if (state.readSerial !== serial || data?.history_before !== before) return;
      const height = scrollEl.scrollHeight, top = scrollEl.scrollTop;
      const pinned = atLatest();
      data.events = page.events.concat(data.events);
      data.history_before = page.history_before;
      olderMessages.hidden = !data.history_before;
      renderTimeline();
      if (!pinned) scrollEl.scrollTop = top + scrollEl.scrollHeight - height;
      else scrollToLatest();
      timelineNav.refresh();
    }).catch(err => {
      if (state.readSerial === serial) toast('加载历史消息失败，' + err.message);
    }).finally(() => {
      if (historyJob !== job) return;
      historyJob = null;
      olderMessages.disabled = false;
    });
  historyJob = job;
  return job;
}
function atLatest() {
  return scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight < 95;
}
function scrollToLatest() {
  if (!scrollEl.clientHeight) return;
  scrollEl.scrollTop = scrollEl.scrollHeight;
  timelineNav.readLatest();
}
jumpLatest.onclick = () => {
  timelineNav.clearReturn();
  scrollToLatest();
};
async function jumpToMessage(seq, focus = false) {
  if (state.workspaceMode !== 'chat') setWorkspaceMode('chat');
  const serial = state.readSerial;
  if (Number(seq) < state.chatData?.history_before) await loadHistory({include:Number(seq)});
  if (serial !== state.readSerial) return;
  if (!timelineNav.follow(seq, focus)) toast('本群时间线中找不到这条消息');
}
function refreshReadingPosition() {
  if (!scrollEl.clientHeight || !state.chatData) return;
  if (jumpLatest.hidden) scrollToLatest();
  timelineNav.refresh();
}
new ResizeObserver(refreshReadingPosition).observe(scrollEl);
$('btn-plan-history').onclick = () => void openPlanHistory();
$('btn-coordination').onclick = () => void openCoordination();
$('co-open-hooks').onclick = () => void openCoordination('presets');
$('co-open-requests').onclick = () => void openCoordination('requests');
$('co-summary').onclick = () => void openCoordination($('co-summary').dataset.tab);

// ==================== THEME & SHELL ====================
function syncThemeIcon() {
  const isDark = document.documentElement.dataset.theme === 'dark';
  $('btn-theme').innerHTML = isDark
    ? `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>`
    : `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>`;
  $('btn-theme').title = isDark ? '切换为浅色主题' : '切换为深色主题';
}

$('btn-theme').onclick = () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  document.documentElement.dataset.theme = next;
  storage('workbench.theme', next);
  syncThemeIcon();
};

function toggleSidebar() {
  if (window.innerWidth <= 840) {
    setDrawers({ nav: !document.body.classList.contains('nav-open') });
  } else {
    const collapsed = document.body.classList.toggle('sidebar-collapsed');
    storage('workbench.sidebar-collapsed', collapsed ? '1' : '');
  }
}

$('btn-collapse-sidebar').onclick = toggleSidebar;
$('btn-mobile-nav').onclick = toggleSidebar;
$('btn-mobile-nav-hub').onclick = toggleSidebar;
$('scrim').onclick = () => setDrawers({});
$('btn-toggle-inspector').onclick = () => {
  const open = !document.body.classList.contains('inspector-open');
  setDrawers({ inspector: open });
  if (open) renderInspector(true);
  $('btn-toggle-inspector').classList.toggle('active', open);
};

$('modal-backdrop').onclick = (e) => {
  if (e.target === $('modal-backdrop')) closeModal();
};
addEventListener('keydown', (e) => {
  if (e.isComposing || document.querySelector('dialog[open]') || !$('modal-backdrop').hidden && e.key !== 'Escape') return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f' && !e.shiftKey && !e.altKey &&
      !$('btn-find-message').hidden && state.view === 'chat' && $('private-drawer').hidden &&
      $('file-preview-pane').hidden && !document.body.matches('.inspector-open,.nav-open')) {
    e.preventDefault();
    timelineNav.open();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && $('private-drawer').hidden) {
    e.preventDefault();
    if (window.innerWidth <= 840) setDrawers({nav:true});
    else if (document.body.classList.contains('sidebar-collapsed')) toggleSidebar();
    $('nav-search').focus();
    $('nav-search').select();
    return;
  }
  if (e.key === 'Escape' && !$('action-confirm').open) {
    if (!$('modal-backdrop').hidden) closeModal();
    else if (!$('private-drawer').hidden) closePrivateDrawer();
    else setDrawers({});
  }
});

// ==================== DRAFT HELPERS ====================
function draftKey(cid) {
  return cid || (state.activeProjectId ? `proj:${state.activeProjectId}` : '_empty');
}
// Text and its recipients must survive a reload together, especially for whispers.
const onceFields = ['once-model', 'once-effort', 'once-temp'];
const uploading = new Set();
let contactApprovals = [];
let changingContact = null;
let audienceVersion = 0;
function currentDraft(attachments = getDraftAttachments()) {
  return {
    text: draftEl.value, targets: [...state.composerTargets], visibility: state.composerVisibility, attachments,
    contact: state.composerContact ?? state.chatData?.chat.liaison ?? null,
    task: state.composerTask, mode: state.composerMode, once: onceFields.map(id => $(id).value),
  };
}
function storeDraft(key, draft) {
  if (draft) state.drafts.set(key, draft);
  else state.drafts.delete(key);
  storage('workbench.composer.' + key, draft ? JSON.stringify(draft) : '');
  storage('workbench.draft.' + key, '');
}
function saveDraft() {
  const key = draftKey(state.activeChatId);
  const draft = draftEl.value || getDraftAttachments(key).length || uploading.has(key) ? currentDraft() : null;
  if (state.composerContact !== false) state.composerContact = draft?.contact ?? null;
  if (!draft && !state.drafts.has(key) && !storage('workbench.draft.' + key)) return;
  storeDraft(key, draft);
}
function clearSubmittedDraft(key, submitted) {
  const sent = JSON.stringify(submitted);
  if (JSON.stringify(loadDraft(key)) !== sent) return false;
  // A newer draft in another tab may already own the shared storage key.
  const stored = storage('workbench.composer.' + key);
  if (stored && stored !== sent) state.drafts.delete(key);
  else storeDraft(key, null);
  return true;
}
function loadDraft(key) {
  if (state.drafts.has(key)) return state.drafts.get(key);
  try {
    const draft = JSON.parse(storage('workbench.composer.' + key));
    if (draft && typeof draft.text === 'string' && Array.isArray(draft.targets)) {
      state.drafts.set(key, draft);
      return draft;
    }
  } catch { /* Older releases stored plain text. */ }
  return {text: storage('workbench.draft.' + key) || '', targets:[]};
}
function restoreDraft(key) {
  const draft = loadDraft(key);
  draftEl.value = draft.text;
  state.composerTargets = [...(draft.targets || [])];
  state.composerContact = Object.hasOwn(draft, 'contact') ? draft.contact :
    (draft.text || draft.attachments?.length || draft.targets?.length ? false : null);
  state.composerVisibility = draft.visibility || 'directed';
  state.composerTask = draft.task || 'direct';
  state.composerMode = draft.mode || 'soft';
  onceFields.forEach((id, i) => { $(id).value = draft.once?.[i] || ''; });
  state.composerOptionsOpen = false;
  $('composer-options-tray').hidden = true;
}
function missingRecipient() {
  if (!state.chatData) return false;
  if (recipientMode(state, draftEl.value) === 'contact') {
    const current = state.chatData.chat.liaison;
    return !current || (state.composerContact && state.composerContact !== current);
  }
  return state.composerTargets.some(id => !getParticipantById(id));
}
function getDraftAttachments(key = draftKey(state.activeChatId)) {
  // Restore files together with the text and recipient, never from another tab mid-edit.
  return state.drafts.get(key)?.attachments || [];
}
function setDraftAttachments(key, list) {
  const active = key === draftKey(state.activeChatId);
  const draft = active ? currentDraft(list) : {...loadDraft(key), attachments:list};
  const saved = draft.text || list.length ? draft : null;
  if (active && state.composerContact !== false) state.composerContact = saved?.contact ?? null;
  storeDraft(key, saved);
}
function addDraftAttachment(entry) {
  const key = draftKey(state.activeChatId);
  const list = [...getDraftAttachments(key)];
  if (list.some((x) => x.id === entry.id)) {
    toast('该资料已在当前消息附件列表中');
    return;
  }
  if (list.length >= 16) {
    toast('单条消息最多附带 16 个不同文件');
    return;
  }
  const {id, name, mime, size, size_bytes, fromLibrary} = entry;
  list.push({id, name, mime, size: size ?? size_bytes, fromLibrary});
  setDraftAttachments(key, list);
  renderComposerAttachments();
  updateComposerState();
}
function renderComposerAttachments() {
  const box = $('composer-attachments');
  if (!box) return;
  const key = draftKey(state.activeChatId);
  const list = getDraftAttachments(key);
  box.hidden = !list.length;
  if (!list.length) {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = list
    .map(
      (item) => `<span class="att-chip">
        <span class="att-chip-name" title="${escapeHtml(item.name || item.id)}">${item.fromLibrary ? '📚 ' : '📎 '}${escapeHtml(
          item.name || item.id,
        )}</span>
        ${(item.size ?? item.size_bytes) != null ? `<span class="att-chip-size mono">${escapeHtml(formatBytes(item.size ?? item.size_bytes))}</span>` : ''}
        <button type="button" class="att-chip-del" data-draft-att-del="${escapeHtml(item.id)}" aria-label="移除附件">✕</button>
      </span>`,
    )
    .join('');
  box.querySelectorAll('[data-draft-att-del]').forEach((btn) => {
    btn.onclick = async () => {
      const id = btn.dataset.draftAttDel;
      const cur = getDraftAttachments(key);
      const item = cur.find((x) => x.id === id);
      setDraftAttachments(key, cur.filter((x) => x.id !== id));
      renderComposerAttachments();
      updateComposerState();
      if (item && !item.fromLibrary && state.activeChatId) {
        try {
          await api.deleteChatAttachment(state.activeChatId, id);
        } catch {
          /* Best effort draft deletion. */
        }
      }
    };
  });
}
async function ensureActiveChatForUpload() {
  if (state.activeChatId) return state.activeChatId;
  if (!state.activeProjectId) {
    openProjectModal(null);
    return null;
  }
  const pid = state.activeProjectId;
  const serial = selectionSerial;
  const created = await api.createChat(pid, '新题目');
  await refreshProjectsList();
  if (serial !== selectionSerial) return null;
  storeDraft(created.id, currentDraft());
  storeDraft(draftKey(null), null);
  draftEl.value = '';
  await selectProject(pid, created.id);
  return created.id;
}
async function uploadComposerFiles(fileList) {
  if (!fileList?.length) return;
  const originalKey = draftKey(state.activeChatId);
  if (uploading.has(originalKey)) return toast('请等这批附件上传完成');
  uploading.add(originalKey);
  updateComposerState();
  let key = originalKey;
  try {
    const cid = await ensureActiveChatForUpload();
    if (!cid) return;
    key = draftKey(cid);
    uploading.add(key);
    updateComposerState();
    await uploadDraftFiles(cid, fileList, () => getDraftAttachments(key), list => {
      setDraftAttachments(key, list);
      if (cid === state.activeChatId) renderComposerAttachments();
    }, toast);
  } catch (err) {
    toast(err.message);
  } finally {
    uploading.delete(originalKey);
    uploading.delete(key);
    updateComposerState();
  }
}
function groupDestination() {
  if (state.composerMode !== 'soft' || recipientMode(state, draftEl.value) !== 'all') return null;
  const options = state.stageActions?.continuations || [];
  return options.find(a => a.token === $('group-continuation').value) || options[0];
}

function resumeOnSend() {
  const dest = groupDestination();
  return state.composerMode === 'soft' && recipientMode(state, draftEl.value) === 'all' &&
    (!dest || dest.target === 'resume') ? state.stageActions?.resume_task_id : null;
}

function groupStartRevision() {
  return state.composerMode === 'soft' && recipientMode(state, draftEl.value) === 'all' &&
    (groupDestination()?.canvas_revision || state.stageActions?.start_workflow_revision);
}

function updateSendButton() {
  const key = draftKey(state.activeChatId);
  const hasContent = Boolean(draftEl.value.trim()) || getDraftAttachments(key).length > 0;
  const pending = state.pendingSend.has(key);
  const privateSend = state.composerVisibility === 'private' && state.composerTargets.length === 1;
  $('send-label').textContent = pending ? '发送中' : uploading.has(key) ? '上传中' :
    privateSend ? '私发' : !state.composerTargets.length && state.composerMode === 'note' ? '记下' :
    groupDestination()?.target === 'discuss' ? '重新讨论' :
    groupDestination()?.target === 'write' ? '发送修改' :
    groupStartRevision() ? '发送并启动' :
    resumeOnSend() || groupDestination() ? '发送并继续' : '发送';
  $('btn-send').disabled =
    !hasContent || pending || uploading.has(key) || !state.activeProjectId ||
    (state.activeChatId && (!state.chatData || changingContact === state.activeChatId)) || missingRecipient();
}
function updateComposerState() {
  draftEl.style.height = 'auto';
  draftEl.style.height = Math.min(draftEl.scrollHeight, 170) + 'px';
  renderContactProgress();
  updateSendButton();
  const fileBtn = $('btn-toggle-files');
  if (fileBtn) fileBtn.disabled = !state.activeChatId;
  const libBtn = $('btn-composer-library');
  if (libBtn) libBtn.disabled = !state.activeProjectId;
  const attBtn = $('btn-composer-attach');
  if (attBtn) attBtn.disabled = !state.activeProjectId || uploading.has(draftKey(state.activeChatId));
  renderNativeNotice();
}

// ==================== VIEW NAVIGATION ====================
function setView(view, hubTab = null) {
  if (view !== state.view) clearMotion();
  const returning = view === 'chat' && state.view === 'hub';
  if (view === 'hub') {
    timelineNav.remember();
    timelineNav.close();
  }
  state.view = view;
  $('view-chat').hidden = view !== 'chat';
  $('inspector').hidden = view !== 'chat';
  $('view-hub').hidden = view !== 'hub';
  $('nav-hub').classList.toggle('active', view === 'hub');
  if (view === 'hub') {
    closePlanHistory();
    closeCoordination();
    closeTriggers();
    closeReports();
    closePrivateDrawer();
    switchHubTab(hubTab || state.hubTab);
  }
  renderSidebarTree(true);
  if (returning && state.activeChatId) void refreshChat().then(checkVisibleLogin);
}

$('nav-hub').onclick = () => {
  setDrawers({});
  setView('hub');
};
$('btn-back-chat').onclick = () => setView('chat');
$('nav-project-settings').onclick = () => {
  setDrawers({});
  void editCurrentProject();
};
$('btn-new-project').onclick = () => {
  setDrawers({});
  openProjectModal(null);
};
$('btn-open-folder').onclick = openProjectFolder;
$('btn-project-rules').onclick = () => editCurrentProject(true);
async function editCurrentProject(rulesOnly = false) {
  const pid = state.activeProjectId, serial = selectionSerial, view = state.view;
  if (pendingProjectId) return;
  if (!pid) return openProjectModal(null);
  const button = $(rulesOnly ? 'btn-project-rules' : 'nav-project-settings');
  button.disabled = true;
  try {
    const project = await api.getProject(pid);
    if (serial !== selectionSerial || state.view !== view || !$('modal-backdrop').hidden) return;
    state.projectDetails.set(pid, project);
    renderRulesButton();
    if (rulesOnly) openRulesEditor(project);
    else openProjectModal(project);
  } catch (err) {
    if (serial === selectionSerial) toast(err.message);
  } finally {
    button.disabled = false;
  }
}
$('crumb-project').onclick = () => {
  if (!state.activeProjectId) return;
  switchInspectorTab('project');
  setDrawers({ inspector: true });
  $('btn-toggle-inspector').classList.add('active');
};

// ==================== SIDEBAR TREE ====================
let rootFolders = [];
const chatFolders = new Map();
const closedFolders = new Set();
const creatingChats = new Set();
let navFilter = 'all';
const navSearch = $('nav-search');
navSearch.oninput = () => renderSidebarTree();
navSearch.onkeydown = (event) => {
  if (event.isComposing) return;
  if (event.key === 'Escape' && (navSearch.value || navFilter !== 'all')) {
    event.preventDefault();
    event.stopPropagation();
    navSearch.value = '';
    navFilter = 'all';
    renderSidebarTree();
  } else if (event.key === 'Enter') {
    $('project-tree').querySelector('[data-open-chat], [data-open-project]')?.click();
  } else if (event.key === 'ArrowDown') {
    event.preventDefault();
    $('project-tree').querySelector('button')?.focus();
  }
};
for (const btn of document.querySelectorAll('[data-nav-filter]')) {
  btn.onclick = () => {
    navFilter = btn.dataset.navFilter;
    renderSidebarTree();
  };
}
$('new-library-folder').onclick = () => folderDialog(null);

function entryMenu(kind, id, label, pid = '') {
  return `<button type="button" class="library-action" data-manage="${kind}" data-id="${escapeHtml(id)}"
    data-pid="${escapeHtml(pid || '')}" aria-label="管理 ${escapeHtml(label)}" title="管理 ${escapeHtml(label)}">⋯</button>`;
}

function groupedEntries(folders, entries, render) {
  if (!folders.length) return entries.filter(e => !e.folder_id).map(render).join('');
  const groups = entriesByFolder(entries);
  const children = id => (groups.get(id) || []).map(render).join('');
  return folders.map((f) => {
    const open = !closedFolders.has(f.id);
    return `<div class="library-entry"><button type="button" class="library-folder" data-folder-toggle="${escapeHtml(f.id)}"
      aria-expanded="${open}">${open ? '▾' : '▸'}　${escapeHtml(f.name)}</button>
      ${entryMenu('sidebar-folders', f.id, f.name, f.project_id)}</div>
      ${open ? `<div class="library-children">${children(f.id)}</div>` : ''}`;
  }).join('') + children(null);
}

function confirmAction(title, message, submitLabel) {
  const dialog = $('action-confirm');
  if (dialog.onclose) return Promise.resolve(false);
  $('confirm-title').textContent = title;
  $('confirm-message').textContent = message;
  $('confirm-submit').textContent = submitLabel;
  dialog.returnValue = 'cancel';
  return new Promise((resolve) => {
    dialog.onclose = () => {
      dialog.onclose = null;
      resolve(dialog.returnValue === 'confirm');
    };
    dialog.showModal();
  });
}

function libraryDialog(title, body, bind) {
  openModal(`<div class="modal-head"><h2 class="modal-title">${escapeHtml(title)}</h2>
    <button type="button" class="icon-btn" data-close aria-label="关闭">✕</button></div>
    <div class="modal-body">${body}<div class="form-error" data-error hidden role="alert"></div></div>`, (dialog) => {
    dialog.querySelector('[data-close]').onclick = closeModal;
    const action = (selector, callback, confirmation) => {
      const btn = dialog.querySelector(selector);
      if (!btn) return;
      btn.onclick = async () => {
        if (confirmation && !await confirmAction(...confirmation)) {
          btn.focus();
          return;
        }
        const buttons = [...dialog.querySelectorAll('button')];
        buttons.forEach((b) => { b.disabled = true; });
        const error = dialog.querySelector('[data-error]');
        error.hidden = true;
        try { await callback(); }
        catch (e) { error.textContent = e.message; error.hidden = false; }
        finally { buttons.forEach((b) => { b.disabled = false; }); }
      };
    };
    bind(dialog, action);
  });
}

function folderDialog(pid, folder = null) {
  libraryDialog(folder ? '管理整理文件夹' : (pid ? '新建群聊整理文件夹' : '新建项目整理文件夹'),
    `<div class="field-group"><label class="ins-label" for="library-name">文件夹名称</label>
      <input id="library-name" class="input" maxlength="80" value="${escapeHtml(folder?.name || '')}"></div>
     <div class="library-actions"><button class="btn btn-primary" data-save>保存文件夹</button>
       ${folder ? '<button class="btn btn-danger" data-remove>解散文件夹</button>' : ''}</div>`, (dlg, action) => {
      action('[data-save]', async () => {
        const name = dlg.querySelector('input').value.trim();
        await api.saveFolder(folder?.id, folder ? { name } : { name, project_id: pid || null });
        await refreshProjectsList();
        closeModal();
      });
      dlg.querySelector('input').onkeydown = (e) => { if (e.key === 'Enter') dlg.querySelector('[data-save]').click(); };
      action('[data-remove]', async () => {
        await api.deleteEntry('sidebar-folders', folder.id);
        closedFolders.delete(folder.id);
        await refreshProjectsList();
        closeModal();
      }, folder && [`解散「${folder.name}」？`, '里面的条目会回到原层级。', '确认解散']);
    });
}

async function deleteSidebarEntry(kind, item, pid) {
  const project = kind === 'projects';
  let deleted;
  try { deleted = await api.deleteEntry(kind, item.id); }
  catch (err) { await refreshProjectsList(); throw err; }
  const activeGone = deleted.chats.includes(state.activeChatId) || (project && item.id === state.activeProjectId);
  if (activeGone) {
    draftEl.value = '';
    state.activeChatId = null;
    state.readSerial++;
    connectChatStream(null);
  }
  for (const id of [...deleted.chats, ...(project ? ['proj:' + item.id] : [])]) {
    storeDraft(id, null);
    gateDrafts.delete(id);
    state.questionDrafts.delete(id);
    state.retries.delete(id);
    storage('workbench.retry.' + id, '');
  }
  if (project) {
    state.projectDetails.delete(item.id);
    state.projectChats.delete(item.id);
    state.expandedProjects.delete(item.id);
    chatFolders.delete(item.id);
    storage('workbench.last-chat.' + item.id, '');
  }
  await refreshProjectsList();
  if (activeGone) {
    const next = project ? state.projects.find((p) => !p.library_deleting)?.id : pid;
    await selectProject(next || null);
  }
  closeModal();
  toast('已删除工作台记录');
}

function attentionButton(chat) {
  if (!chat?.attention_key) return '';
  const ignored = chat.ignored_attention;
  const tip = ignored ? `把「${ignored}」放回待处理` : `仅隐藏这次「${chat.attention}」提醒，保留原状态和操作`;
  return `<button type="button" class="btn btn-ghost btn-sm" data-toggle-attention title="${escapeHtml(tip)}">${ignored ? '恢复提醒' : '忽略提醒'}</button>`;
}

async function toggleAttention(chat) {
  const ignore = !chat.ignored_attention;
  try {
    await api.setAttention(chat.id, chat.attention_key, ignore);
  } finally {
    await refreshProjectsList();
  }
  toast(ignore ? '已忽略本次提醒，新的待处理事项仍会提示' : '已恢复本次提醒');
}

function manageEntry(kind, id, pid) {
  const project = kind === 'projects';
  const folders = pid ? chatFolders.get(pid) || [] : rootFolders;
  if (kind === 'sidebar-folders') return folderDialog(pid, folders.find((f) => f.id === id));
  const item = project ? state.projects.find((p) => p.id === id) : state.projectChats.get(pid)?.find((c) => c.id === id);
  if (!item) return;
  const name = project ? item.name : item.title;
  libraryDialog(`管理${project ? '项目' : '群聊'}「${name}」`, `
    ${item.attention_key ? `<div class="library-actions">${escapeHtml(item.attention || item.ignored_attention)}
      ${attentionButton(item)}</div>` : ''}
    <div class="field-group"><label class="ins-label" for="library-destination">整理到</label>
      <select id="library-destination" class="input"><option value="">${project ? '项目列表' : '本项目群聊列表'}</option>
      ${folders.map((f) => `<option value="${escapeHtml(f.id)}" ${f.id === item.folder_id ? 'selected' : ''}>${escapeHtml(f.name)}</option>`).join('')}</select></div>
    <div class="library-actions"><button class="btn btn-primary" data-move>保存位置</button>
      ${project ? '<button class="btn btn-secondary" data-new>新建群聊整理文件夹</button>' : ''}
      <button class="btn btn-danger" data-delete>${item.library_deleting ? '继续删除' : '删除' + (project ? '项目' : '群聊')}</button></div>`, (dlg, action) => {
      action('[data-toggle-attention]', async () => {
        await toggleAttention(item);
        closeModal();
      });
      action('[data-move]', async () => {
        await api.moveEntry(kind, id, dlg.querySelector('select').value || null);
        await refreshProjectsList();
        closeModal();
      });
      action('[data-new]', () => folderDialog(id));
      const scope = project ? `其中 ${state.projectChats.get(id)?.length || 0} 个群聊的` : '此群的';
      action('[data-delete]', () => deleteSidebarEntry(kind, item, pid), [
        `删除${project ? '项目' : '群聊'}「${name}」？`,
        `将清除${scope}工作台历史及支持清理的专属原生会话。项目文件和其他客户端的会话副本会保留。`, '确认删除',
      ]);
    });
}

function chatLink(p, c, result = false) {
  const active = state.view === 'chat' && c.id === state.activeChatId;
  const status = c.attention || (c.workflow_status === 'stopping' ? '正在暂停' : c.busy ? '运行中' : '');
  const name = c.title || '新题目';
  return `<div class="library-entry"><button type="button" class="chat-link${active ? ' active' : ''}" data-open-chat="${escapeHtml(c.id)}"
      data-proj-id="${escapeHtml(p.id)}" title="${escapeHtml(p.name + ' / ' + name)}" ${active ? 'aria-current="page"' : ''}>
      <span class="chat-link-title">${escapeHtml(name)}${result ? `<small>${escapeHtml(p.name)}</small>` : ''}</span>
      ${status ? `<span class="chat-status ${c.attention ? 'attention' : 'busy'}${c.attention_severity === 'error' ? ' err' : ''}">${escapeHtml(status)}</span>` : ''}
    </button>${entryMenu('chats', c.id, name, p.id)}</div>`;
}

function renderSidebarTree(force = false) {
  $('project-count').textContent = String(state.projects.length);
  const search = navSearch.value.trim();
  const filtered = search || navFilter !== 'all';
  const sig = JSON.stringify([
    search, navFilter, [...creatingChats],
    state.view,
    state.activeProjectId,
    state.activeChatId,
    [...state.expandedProjects].sort(),
    [...closedFolders].sort(), rootFolders, [...chatFolders],
    state.projects, [...state.projectChats],
  ]);
  if (!force && sig === state.treeSig) return;
  state.treeSig = sig;

  const tree = $('project-tree');
  const counts = sidebarCounts(state.projectChats);
  $('nav-attention').textContent = counts.attention || '';
  $('nav-busy').textContent = counts.busy || '';
  $('project-head').hidden = Boolean(filtered);
  document.querySelectorAll('[data-nav-filter]').forEach(b =>
    b.setAttribute('aria-pressed', String(navFilter === b.dataset.navFilter)));
  if (!state.projects.length && !rootFolders.length) {
    tree.innerHTML = `<div style="padding:14px 10px;font-size:12px;color:var(--text-muted)">暂无项目，点击上方「新建项目」开始。</div>`;
    return;
  }

  if (filtered) {
    const matches = sidebarResults(state.projects, state.projectChats, rootFolders.concat(...chatFolders.values()), search, navFilter);
    tree.innerHTML = matches.map(({project:p, chat:c}) => c ? chatLink(p, c, true) :
      `<button type="button" class="chat-link" data-open-project="${escapeHtml(p.id)}">${escapeHtml(p.name)}</button>`).join('') ||
      `<div class="nav-empty">${search ? '没有匹配的项目或群聊' : navFilter === 'busy' ? '没有正在运行的群聊' : '没有待处理的群聊'}</div>`;
  } else {
    tree.innerHTML = groupedEntries(rootFolders, state.projects, (p) => {
      const expanded = state.expandedProjects.has(p.id);
      const chats = state.projectChats.get(p.id) || [];
      const attention = counts.pending.get(p.id) || 0;
      const creating = creatingChats.has(p.id);

      const chatsHtml = expanded
        ? `<div class="proj-chats">
            ${groupedEntries(chatFolders.get(p.id) || [], chats, c => chatLink(p, c))}
            <div class="new-chat-actions">
              <button type="button" class="chat-add-btn" data-new-chat="${escapeHtml(p.id)}" title="使用默认成员与流程" ${creating ? 'disabled' : ''}>
                ${creating ? '创建中…' : '＋ 新建群聊'}
              </button>
              <button type="button" class="custom-chat-btn" data-custom-chat="${escapeHtml(p.id)}" title="指定标题、成员与讨论方式" ${creating ? 'disabled' : ''}>自选</button>
            </div>
          </div>`
        : '';

      return `<div class="proj-group${expanded ? ' expanded' : ''}">
        <div class="proj-row${p.id === state.activeProjectId ? ' current' : ''}">
          <button type="button" class="project-toggle" data-toggle-proj="${escapeHtml(p.id)}" aria-expanded="${expanded}" aria-label="${expanded ? '收起' : '展开'}${escapeHtml(p.name)}">
            <svg class="proj-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><polyline points="9 18 15 12 9 6"/></svg>
          </button>
          <button type="button" class="proj-name" data-open-project="${escapeHtml(p.id)}" title="${escapeHtml(p.path || p.name)}">${escapeHtml(p.name)}</button>
          ${!expanded && attention ? `<span class="chat-status attention">${attention} 待处理</span>` : ''}
          ${entryMenu('projects', p.id, p.name)}
        </div>
        ${chatsHtml}
      </div>`;
    });
  }

  tree.querySelectorAll('[data-folder-toggle]').forEach((btn) => {
    btn.onclick = () => {
      const id = btn.dataset.folderToggle;
      if (closedFolders.has(id)) closedFolders.delete(id);
      else closedFolders.add(id);
      renderSidebarTree(true);
    };
  });
  tree.querySelectorAll('[data-manage]').forEach((btn) => {
    btn.onclick = (event) => {
      event.stopPropagation();
      manageEntry(btn.dataset.manage, btn.dataset.id, btn.dataset.pid);
    };
  });

  tree.querySelectorAll('[data-toggle-proj]').forEach((row) => {
    row.onclick = () => {
      const pid = row.dataset.toggleProj;
      if (state.expandedProjects.has(pid)) state.expandedProjects.delete(pid);
      else state.expandedProjects.add(pid);
      renderSidebarTree(true);
      tree.querySelector(`[data-toggle-proj="${CSS.escape(pid)}"]`)?.focus({preventScroll:true});
    };
  });
  tree.querySelectorAll('[data-open-project]').forEach(btn => {
    btn.onclick = () => {
      const pid = btn.dataset.openProject;
      if (state.projects.find(p => p.id === pid)?.library_deleting) return manageEntry('projects',pid);
      if (pid === state.activeProjectId && state.view === 'chat' && !pendingProjectId) {
        return tree.querySelector(`[data-toggle-proj="${CSS.escape(pid)}"]`)?.click();
      }
      setDrawers({});
      void selectProject(pid);
    };
  });
  tree.querySelectorAll('[data-open-chat]').forEach((btn) => {
    btn.onclick = () => {
      setDrawers({});
      const pending = state.projectChats.get(btn.dataset.projId)?.find((c) => c.id === btn.dataset.openChat)?.library_deleting;
      if (pending) manageEntry('chats', btn.dataset.openChat, btn.dataset.projId);
      else {
        navSearch.value = '';
        navFilter = 'all';
        if (btn.dataset.openChat === state.activeChatId && !pendingProjectId) {
          setView('chat');
          state.expandedProjects.add(btn.dataset.projId);
          renderSidebarTree();
        } else void selectProject(btn.dataset.projId, btn.dataset.openChat);
      }
    };
  });
  tree.querySelectorAll('[data-new-chat]').forEach((btn) => {
    btn.onclick = async () => {
      const pid = btn.dataset.newChat;
      if (creatingChats.has(pid)) return;
      const serial = selectionSerial;
      const fromView = state.view;
      creatingChats.add(pid);
      renderSidebarTree();
      try {
        const created = await api.createChat(pid);
        await refreshProjectsList();
        if (serial !== selectionSerial || state.view !== fromView) return;
        setDrawers({});
        await selectProject(pid, created.id);
        if (state.activeChatId === created.id) draftEl.focus();
      } catch (error) {
        toast(error.message);
      } finally {
        creatingChats.delete(pid);
        renderSidebarTree();
      }
    };
  });
  tree.querySelectorAll('[data-custom-chat]').forEach(btn => {
    btn.onclick = () => { setDrawers({}); void openNewChatModal(btn.dataset.customChat); };
  });
}

// ==================== SSE STREAMING MANAGEMENT ====================
let sseRefreshTimer = null;
function scheduleRefreshFromSse() {
  if (sseRefreshTimer) return;
  sseRefreshTimer = setTimeout(() => {
    sseRefreshTimer = null;
    if (state.activeChatId && state.view === 'chat') void refreshChat();
  }, 160);
}

function connectChatStream(cid, afterSeq) {
  state.chatStream?.close();
  state.chatStream = null;
  clearTimeout(sseRefreshTimer);
  sseRefreshTimer = null;
  state.sseStatus = 'closed';
  let activityTimer, streamFrame, reconnecting = false;
  const dirtyRuns = new Set();
  function paintStream(runId) {
    dirtyRuns.add(runId);
    if (streamFrame) return;
    streamFrame = requestAnimationFrame(() => {
      streamFrame = null;
      if (state.chatStream !== stream || state.view !== 'chat') return;
      const pinned = atLatest();
      for (const id of dirtyRuns) {
        const card = $('live-streams').querySelector(`[data-stream-id="${Number(id)}"]`);
        const buf = state.streamBuffers.get(id);
        if (!card || !buf) {
          renderLiveStreams();
          break;
        }
        updateStreamContent(card, buf);
      }
      if (pinned) scrollToLatest();
      for (const id of dirtyRuns) patchCodePaneStream(id);
      renderContactProgress();
      dirtyRuns.clear();
    });
  }
  const dot = $('sse-indicator');
  if (!cid) {
    dot.hidden = true;
    return;
  }
  dot.hidden = false;
  const activity = state.chatData?.latest_activity?.id || 0;
  const stream = openSseStream(`/api/chats/${encodeURIComponent(cid)}/events?after=${afterSeq || 0}&activity=${activity}`, {
    onState: (s) => {
      if (s === 'closed' || state.activeChatId !== cid) return;
      state.sseStatus = s;
      dot.className = `sse-dot ${s === 'live' ? 'live' : s === 'reconnecting' ? 'reconnecting' : ''}`;
      dot.title = s === 'live' ? '实时 SSE 已连接' : s === 'reconnecting' ? 'SSE 正在重连…' : 'SSE 未连接';
      if (s === 'reconnecting') {
        reconnecting = true;
        showConnection('连接中断，正在自动重连…');
      } else if (s === 'live' && (reconnecting || !$('connection-bar').hidden)) {
        reconnecting = false;
        scheduleRefreshFromSse();
      }
    },
    onEvent: (evType, payload) => {
      if (state.chatStream !== stream || state.activeChatId !== cid) return;
      if (['reasoning_delta','review_read'].includes(payload.kind) || payload.event_type === 'reasoning_delta') {
        // Never surface raw internal chain-of-thought.
        return;
      }
      const events = state.chatData?.chat?.id === cid && state.chatData.events;
      if (payload.visibility === 'private') return;
      if (events && payload.id) {
        if (payload.id <= (events.at(-1)?.id || 0)) return;
        events.push(payload);
        if (isWorkerEvent(payload) && !activityTimer &&
            (payload.kind !== 'delta' || state.workspaceMode === 'code' || timelineEl.querySelector('[data-worker-run][open]'))) {
          activityTimer = setTimeout(() => {
            activityTimer = null;
            if (state.chatStream !== stream || state.view !== 'chat') return;
            renderTimeline();
            if (state.workspaceMode === 'code') renderCodeWorkspace();
          }, 160);
        }
      }
      if (payload.id && payload.kind !== 'delta') activityEvent(payload);
      if (payload.event_type === 'workflow_completed') notifyCompletion(cid, payload);
      if (['workflow_status', 'workflow_result', 'workflow_tool', 'workflow_completed', 'workflow_followup_error'].includes(payload.event_type)) {
        onWorkflowSseEvent(payload);
      }
      if (DELIVERY_RECEIPTS.has(payload.event_type) || ['supplement_delivered','mention_reply'].includes(payload.event_type)) {
        scheduleRefreshFromSse();
        return;
      }
      if (payload.kind === 'delta' && payload.run_id) {
        const buf = state.streamBuffers.get(payload.run_id) || {
          run_id: payload.run_id,
          actor: payload.author_id || payload.actor,
          tag: payload.author_tag || payload.actor,
          text: '',
          lastTool: null,
          toolCount: 0,
        };
        buf.text += payload.text || '';
        state.streamBuffers.set(payload.run_id, buf);
        paintStream(payload.run_id);
        return;
      }
      if ((payload.kind === 'tool' || payload.kind === 'progress') && payload.run_id) {
        const buf = state.streamBuffers.get(payload.run_id) || {
          run_id: payload.run_id,
          actor: payload.author_id || payload.actor,
          tag: payload.author_tag || payload.actor,
          text: '',
          lastTool: null,
          toolCount: 0,
        };
        buf.lastTool = parseToolEvent(payload.text, payload.tool_receipt);
        buf.toolCount = (buf.toolCount || 0) + 1;
        state.streamBuffers.set(payload.run_id, buf);
        paintStream(payload.run_id);
        if (payload.event_type === 'member_status' || !state.chatData?.runs.some(r => r.id === payload.run_id)) {
          scheduleRefreshFromSse();
        }
        return;
      }
      if (payload.run_id && (payload.kind === 'message' || payload.kind === 'error') && payload.event_type !== 'native_approval') {
        state.streamBuffers.delete(payload.run_id);
        if (state.view === 'hub' && state.hubTab === 'accounts') void refreshLoginView();
        if (state.view === 'chat' && state.expandedSeatId && state.expandedSeatId === (payload.author_id || payload.actor)) {
          void refreshActiveSeatModels();
        }
      }
      scheduleRefreshFromSse();
    },
  });
  state.chatStream = stream;
}

// ==================== PROJECT & CHAT SELECTION ====================
let selectionSerial = 0;
let pendingProjectId = null;
async function selectProject(pid, cid = null, prepared = null) {
  const serial = ++selectionSerial;
  const activate = pid && pid !== state.activeProjectId && !prepared;
  closePlanHistory();
  closeCoordination();
  closeTriggers();
  closeReports();
  pendingProjectId = pid;
  renderNativeNotice();
  try {
    if (pid && (pid !== state.activeProjectId || prepared)) {
      const detail = prepared || await api.getProject(pid);
      if (serial !== selectionSerial) return;
      state.projectDetails.set(pid, detail);
    }
  } catch (err) {
    if (serial === selectionSerial) {
      if (err.status || state.activeProjectId) toast(err.message);
      else throw err;
    }
    return;
  } finally {
    if (serial === selectionSerial) {
      pendingProjectId = null;
      renderNativeNotice();
    }
  }
  const chats = (state.projectChats.get(pid) || []).filter((c) => !c.library_deleting);
  const remembered = storage('workbench.last-chat.' + pid);
  cid = cid || chats.find((c) => c.id === remembered)?.id || chats[0]?.id || null;
  closePrivateDrawer();
  timelineNav.switchRoom(cid);
  state.chatStream?.close();
  state.chatStream = null;

  state.activeProjectId = pid;
  state.activeChatId = cid;
  if (pid) {
    state.expandedProjects.add(pid);
    closedFolders.delete(state.projects.find(p => p.id === pid)?.folder_id);
    closedFolders.delete(chats.find(c => c.id === cid)?.folder_id);
  }
  state.readSerial++;
  state.chatData = null;
  state.discussion = null;
  state.stageActions = null;
  state.executionTrace = null;
  state.pauseState = 'idle';
  state.advancingToken = null;
  state.aligningToken = null;
  state.skillsCatalog = null;
  state.focusedCodeSeat = null;
  state.modelsBySeat.clear();
  state.seatModelSerials.clear();
  state.streamBuffers.clear();
  state.eventNodes.clear();
  clearRunActivity();
  historyJob = null;
  olderMessages.hidden = true;
  olderMessages.disabled = false;
  resetFilePreviewForChat(cid);
  clearMotion();
  resetWorkflowForChat(cid);
  timelineEl.replaceChildren();
  $('live-streams').hidden = true;
  $('decision-gate').hidden = true;
  $('merge-banner').hidden = true;
  scrollEl.scrollTop = 0;
  jumpLatest.hidden = true;
  state.sendNotice = '';
  showConnection('');
  updateNotices();
  storage('workbench.last-project', pid);
  storage('workbench.last-chat', cid);
  if (pid) storage('workbench.last-chat.' + pid, cid);

  setView('chat');
  restoreDraft(draftKey(cid));
  renderComposerAttachments();
  updateComposerState();
  renderWorkspaceChrome();
  renderCodeWorkspace();
  renderWorkflowWorkspace();
  renderInspector(true);
  renderSidebarTree(true);
  renderEmptyState();

  const chatReady = cid && refreshChat();
  if (activate) void activateProject(pid);
  else if (pid && !prepared) void refreshProjectDetail(pid);
  await chatReady;
}

// ==================== WORKSPACE TOPBAR, ARENA STRIP & COMPOSER TARGETS ====================
function pendingSupplementsHtml(stage, chat, showText = false) {
  const pending = stage?.pending_supplements;
  if (!pending?.length) return '';
  const ledger = stage.supplement_deliveries;
  const receipts = new Map((ledger || []).map(item => [item.id, item]));
  const recipients = supplementRecipients(state.chatData.runs, ledger, pending);
  return pending.map(m => `<div class="supplement-item">
    <a class="mono" href="#message-${m.id}" data-ref="${m.id}" title="${escapeHtml(m.text)}">#${m.id}</a>
    ${supplementReceiptBadges(receipts.get(m.id)?.sending ? 'sending' : 'pending', recipients.get(m.id), chat.review_decision)}
    ${supplementWithdrawalButton(receipts.get(m.id))}
    ${showText ? `<span class="supplement-body">${escapeHtml(m.text)}</span>` : ''}
  </div>`).join('');
}

function renderWorkspaceChrome() {
  renderRulesButton();
  const proj =
    state.projectDetails.get(state.activeProjectId) ||
    state.projects.find((p) => p.id === state.activeProjectId);
  const chat = state.chatData?.chat;
  const participants = state.chatData?.participants || [];
  const runs = state.chatData?.runs || [];
  const events = state.chatData?.events || [];
  $('btn-plan-history').hidden = !chat;
  renderCoordinationBar(state.chatData, codeWorkflowOverview());
  $('btn-find-message').hidden = !chat || state.workspaceMode !== 'chat';

  $('crumb-project').textContent = proj ? proj.name : '未选择项目';
  $('crumb-project').title = proj?.path || '';
  const listed = (state.projectChats.get(state.activeProjectId) || []).find((c) => c.id === state.activeChatId);
  const title = chat?.title || listed?.title || (proj ? '暂无群聊' : '新建项目开始');
  $('crumb-chat').textContent = title;
  $('crumb-chat').title = title;
  document.title = proj ? `${title} · ${proj.name} · Agent Workbench` : 'Agent Workbench';

  const badge = $('phase-badge');
  const controls = $('contextual-controls');
  const seatCountEl = $('config-seat-count');

  if (!chat) {
    badge.hidden = true;
    controls.innerHTML = '';
    if (seatCountEl) seatCountEl.hidden = true;
    $('running-bar').hidden = true;
    updateCodeModeBadge();
    updateWorkflowModeBadge();
    renderComposerControls();
    return;
  }

  updateCodeModeBadge();
  updateWorkflowModeBadge();
  if (seatCountEl) {
    seatCountEl.hidden = !participants.length;
    seatCountEl.textContent = String(participants.length);
  }

  const active = getActiveRuns(runs);
  const busy = active.length > 0;
  const lastRun = runs.findLast((r) => r.role !== 'direct' && r.role !== 'direct_review');
  const approvals = waitingApprovals(events, runs);
  contactApprovals = approvals;
  const waitingRuns = runs.filter((r) => r.status === 'waiting_user');
  const paused = state.stageActions?.workflow_status === 'waiting_human';
  const reason = paused && state.stageActions.wait_reason;
  const ignoredStop = reason && reason.label === listed?.ignored_attention;
  let pInfo = PHASES[chat.phase] || { label: chat.phase, tone: '', tip: '随时可插话或对单个成员下令' };
  if (approvals.length) {
    pInfo = {label:'待授权', tone:'violet', tip:'点击输入框上方的成员名称，查看原生权限请求'};
  } else if (waitingRuns.length) {
    pInfo = {label:'待回答', tone:'violet', tip:'点击输入框上方的提问，回答后继续'};
  } else if (reason) {
    pInfo = {label:reason.label, tone:reason.severity === 'error' ? 'err' : reason.severity === 'info' ? 'blue' : 'amber',
      tip:[reason.message, reason.action].filter(Boolean).join(' ')};
  } else if (paused) {
    pInfo = {label:'工作流已暂停', tone:'amber', tip:'打开工作流查看当前步骤'};
  } else if (state.stageActions?.workflow_status === 'stopping') {
    pInfo = {label:'正在暂停', tone:'amber', tip:'正在等待原生任务退出'};
  } else if (busy && ['done','intake'].includes(chat.phase)) {
    pInfo = {label:active.length === 1 ? runLabel(active[0]) : '成员处理中', tone:'blue', tip:'查看下方的成员进度'};
  }

  badge.hidden = false;
  badge.className = `phase-badge${pInfo.tone ? ' tone-' + pInfo.tone : ''}`;
  badge.title = pInfo.tip;
  const dotCls = pInfo.tone || '';
  badge.innerHTML = `<span class="status-dot ${dotCls}${busy ? ' pulse' : ''}"></span>${escapeHtml(pInfo.label)}`;

  // Contextual Controls (includes dynamic stage-advance buttons from GET /stage-actions)
  const stageState = state.stageActions;
  const stageActions = stageState?.actions || [];
  const alignAction = stageState?.alignment || null;
  const overview = codeWorkflowOverview();
  const workflow = overview?.id ? overview : getActiveWorkflowRun();
  const workflowControls = Boolean(workflow) || chat.phase === 'workflow' || stageState?.phase === 'workflow';
  const handoffBusy = !workflowControls && (chat.phase === 'handoff' || stageState?.phase === 'handoff');
  const btns = [];
  if (workflowControls) {
    if (state.workspaceMode !== 'workflow') {
      if (state.workspaceMode === 'chat') btns.push(workflowPlaybackHtml(workflow));
      if ((workflow?.status || stageState?.workflow_status) === 'waiting_human') {
        btns.push(ignoredStop
          ? '<button type="button" class="btn btn-ghost btn-sm" data-open-workflow-view>查看当前步骤</button>'
          : '<button type="button" class="btn btn-primary btn-sm" data-open-workflow-view>处理当前步骤</button>');
      }
    }
  } else if (handoffBusy) {
    btns.push(
      `<span class="pill stance-refine handoff-status-pill">${escapeHtml(stageState?.status_text || '正在交接')}</span>`,
    );
    btns.push(`<button type="button" class="btn btn-secondary btn-sm" data-ctrl="暂停">取消后续派发</button>`);
  } else {
    if (alignAction && (chat.phase !== 'awaiting_approval' || state.workspaceMode === 'code')) {
      const alignBusy = Boolean(state.aligningToken);
      btns.push(
        `<button type="button" class="btn btn-secondary btn-sm" data-align-token="${escapeHtml(alignAction.token)}" title="由 @${escapeHtml(
          alignAction.seat,
        )} 核对歧义并向你提问，不改变当前阶段"${alignBusy ? ' disabled' : ''}>${
          state.aligningToken === alignAction.token ? '对齐请求中…' : '请审查席位对齐想法'
        }</button>`,
      );
    }
    const visibleStageActions =
      chat.phase === 'awaiting_approval' && state.workspaceMode !== 'code' ? [] : stageActions;
    for (const action of visibleStageActions) {
      const skippedDesc = (action.skipped_steps || [])
        .map((s) => `${ROLES[s.role] || (s.role === 'discussion' ? '讨论' : s.role)}（${(s.seats || []).join('、')}）`)
        .join(' → ');
      const seatDesc = action.seats?.length ? `接手：${action.seats.map((s) => '@' + s).join(' ')}` : '';
      const tip = [skippedDesc ? `越过：${skippedDesc}` : '', seatDesc].filter(Boolean).join(' · ');
      const cls =
        action.target === 'continue_owner'
          ? 'btn-ok'
          : action.target === 'summary' || !action.skipped?.length
            ? 'btn-primary'
            : 'btn-secondary';
      const isPending = state.advancingToken === action.token;
      btns.push(
        `<button type="button" class="btn ${cls} btn-sm" data-stage-token="${escapeHtml(action.token)}"${
          tip ? ` title="${escapeHtml(tip)}"` : ''
        }${state.advancingToken ? ' disabled' : ''}>${escapeHtml(isPending ? '提交中…' : action.label)}</button>`,
      );
    }
  }
  const pState = state.pauseState || chat.pause_state || (busy ? 'active' : 'idle');
  if (!handoffBusy && !workflowControls) {
    if (pState === 'active') {
      btns.push(`<button type="button" class="btn btn-danger btn-sm" data-pause-all>■ 全部暂停</button>`);
    } else if (pState === 'stopping') {
      btns.push(`<button type="button" class="btn btn-secondary btn-sm" disabled>正在停止…</button>`);
    } else if (pState === 'exit_unknown') {
      btns.push(`<span class="sync-badge warn" title="部分任务退出状态未知，请核对进程与工作区">需核对退出情况</span>`);
    } else if (pState === 'paused' && chat.phase !== 'paused') {
      btns.push(`<span class="sync-badge warn">已暂停</span>`);
    }
  }
  if (!busy && !handoffBusy && !workflowControls && pState !== 'stopping') {
    if (chat.phase === 'ready' && chat.contract_id && !stageActions.length) {
      btns.push(`<button type="button" class="btn btn-ok btn-sm" data-exec="start">▶ 开始写代码</button>`);
    }
    if (chat.phase === 'merge_conflict') {
      btns.push(`<button type="button" class="btn btn-primary btn-sm" data-exec="merge">🌿 继续合并</button>`);
    }
    if (chat.phase === 'paused' && chat.review_decision) {
      btns.push(reviewDecisionButtonsHtml(chat.review_decision));
    } else if (showPausedRunControls(chat, lastRun)) {
      if (!lastRun.review_action_required) {
        const stage = chat.stage_recovery;
        if (stage && stage.target !== stage.seat) {
          btns.push(`<button type="button" class="btn btn-primary btn-sm" data-run-action="skip" data-seat="${escapeHtml(stage.seat)}" data-run-id="${stage.run_id}" data-to="${escapeHtml(stage.target)}">交给 @${escapeHtml(stage.target)} 继续</button>`);
        } else {
          btns.push(`<button type="button" class="btn btn-primary btn-sm" data-ctrl="继续">▶ 继续</button>`);
        }
      }
      if (chat.contract_id && (chat.scope === 'backend' || chat.scope === 'fullstack')) {
        btns.push(`<button type="button" class="btn btn-secondary btn-sm" data-ctrl="修改后端">修改后端</button>`);
      }
      btns.push(`<button type="button" class="btn btn-secondary btn-sm" data-exec="revise">重新讨论</button>`);
    }
    if ((chat.phase === 'done' || chat.phase === 'ready') && chat.contract_id) {
      btns.push(`<button type="button" class="btn btn-ghost btn-sm" data-exec="revise">↺ 修订方案</button>`);
    }
    if (
      !state.discussion?.configured &&
      (chat.phase === 'intake' || chat.phase === 'ready') &&
      events.some((e) => e.event_type === 'intake' || (e.kind === 'message' && e.actor === chat.discussion?.order?.[0]))
    ) {
      btns.push(`<button type="button" class="btn btn-secondary btn-sm" data-ctrl="开始答辩">开始答辩</button>`);
    }
  }
  if (!state.discussion?.manual_approval && chat.phase !== 'done' && !handoffBusy && !workflowControls) {
    btns.push(
      chat.auto_dev
        ? `<button type="button" class="btn btn-ghost btn-sm" data-ctrl="只讨论">切为仅讨论</button>`
        : `<button type="button" class="btn btn-ghost btn-sm" data-ctrl="恢复自动开发">恢复自动开发</button>`,
    );
  }

  controls.innerHTML = btns.join('') + attentionButton(listed);
  const reminder = controls.querySelector('[data-toggle-attention]');
  if (reminder) reminder.onclick = async () => {
    reminder.disabled = true;
    try { await toggleAttention(listed); }
    catch (err) { toast(err.message); }
    finally { reminder.disabled = false; }
  };
  controls.querySelectorAll('[data-align-token]').forEach((b) => {
    b.onclick = () => {
      const action = state.stageActions?.alignment;
      if (action && action.token === b.dataset.alignToken) void submitAlignment(action);
    };
  });
  controls.querySelectorAll('[data-stage-token]').forEach((b) => {
    b.onclick = () => {
      const action = (state.stageActions?.actions || []).find((a) => a.token === b.dataset.stageToken);
      if (action) void submitStageAdvance(action);
    };
  });
  controls.querySelectorAll('[data-run-action]').forEach((b) => (b.onclick = () => void submitRunAction(b)));
  controls.querySelectorAll('[data-review-command]').forEach((b) => (b.onclick = () => void submitReviewDecision(b)));
  controls.querySelectorAll('[data-pause-all]').forEach((b) => (b.onclick = () => void requestPauseAll()));
  controls.querySelectorAll('[data-ctrl]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try { await sendControlCommand(b.dataset.ctrl); }
      finally { b.disabled = false; }
    };
  });
  controls.querySelectorAll('[data-exec]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        if (b.dataset.exec === 'start') {
          await api.startExecution(state.activeChatId);
          setWorkspaceMode('code');
        } else if (b.dataset.exec === 'revise') await api.reviseExecution(state.activeChatId);
        else if (b.dataset.exec === 'merge') await api.mergeExecution(state.activeChatId);
        await refreshChat();
      } catch (err) {
        toast(err.message);
      } finally {
        b.disabled = false;
      }
    };
  });

  // Live Running Bar (active runs, waiting user questions, handoff stopping status, and pending undelivered supplements)
  const runBar = $('running-bar');
  const pendingSupps = stageState?.pending_supplements || [];
  const statusText = stageState?.status_text || '';
  const waitingQuestions = waitingRuns
    .map((r) => {
      const qEv = events.findLast((e) => e.event_type === 'agent_question' && e.run_id === r.id);
      return qEv ? { run: r, seq: qEv.seq || qEv.id, seat: r.participant_id || r.actor } : null;
    })
    .filter(Boolean);
  if ((reason && !ignoredStop) || active.length || waitingQuestions.length || approvals.length || handoffBusy || statusText || (pendingSupps.length && chat.phase !== 'done')) {
    runBar.hidden = false;
    const questionBadges = waitingQuestions
      .map((item) => {
        const seat = getParticipantById(item.seat);
        return `<a class="pill proposal" href="#message-${item.seq}" data-focus-question="${item.seq}">等待回答 ${escapeHtml(
          seat?.display_tag || '@' + item.seat,
        )} 提问 #${item.seq} →</a>`;
      })
      .join('');
    const canResume = paused && stageState.resume_task_id && (pendingSupps.length || reason);
    const waitKey = reason ? [chat.id, stageState.current_entry_id, reason.code, reason.task_id].join('/') : '';
    const keepOpen = waitKey && runBar.dataset.waitKey === waitKey && runBar.querySelector('.wait-reason details[open]');
    runBar.dataset.waitKey = waitKey;
    runBar.innerHTML = `
      ${reason && !ignoredStop ? waitReasonHtml(reason) : ''}
      <div class="running-bar-left">
        ${workflowTimeHtml(stageState?.timing)}
        ${reason && !active.length && !waitingQuestions.length && !approvals.length ? '' :
          `<span class="status-dot ${waitingQuestions.length || approvals.length ? 'violet' : handoffBusy || statusText || paused ? 'amber' : 'ok'} pulse"></span>`}
        ${paused && !reason && pendingSupps.length ? `<strong>${canResume ? '工作流已暂停' : '等待处理当前步骤'}</strong>` : ''}
        ${statusText ? `<strong style="color:var(--text)">${escapeHtml(statusText)}</strong>` : ''}
        ${approvals.map(e => `<a class="pill proposal" href="#message-${e.id}" data-focus-question="${e.id}">${escapeHtml(e.author_tag || e.actor)} 待授权 →</a>`).join('')}
        ${questionBadges}
        ${active.filter(r => !approvals.some(e => e.run_id === r.id))
          .map((r) => {
            const seatId = r.participant_id || r.actor;
            const seat = getParticipantById(seatId);
            return `<span class="pill">
              <strong>${escapeHtml(seat?.display_tag || seatId)}</strong>
              <span>${escapeHtml(runLabel(r))}</span>
              ${
                r.status !== 'stopping'
                  ? `<button type="button" class="link-btn" style="color:var(--err);margin-left:3px" data-quick-stop="${escapeHtml(
                      seatId,
                    )}" data-run-id="${r.id}" title="仅停止该成员">停</button>`
                  : ''
              }
            </span>`;
          })
          .join('')}
        ${chat.phase !== 'done' ? pendingSupplementsHtml(stageState, chat) : ''}
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-shrink:0">
        ${active.length ? '<button type="button" class="btn btn-secondary btn-xs" data-open-code-view>查看运行 →</button>' : ''}
        ${reason?.code === 'merge_decision' ? `${mergeCountdownHtml(workflow?.id === stageState.workflow_run_id
          ? workflow.entries?.find(e => e.id === stageState.current_entry_id)?.merge_review : null)}
          <button type="button" class="btn btn-primary btn-xs" data-wf-merge-review
          data-flow-id="${stageState.workflow_run_id}" data-flow-entry="${stageState.current_entry_id}">查看合并说明</button>` :
          canResume ? `<button type="button" class="btn btn-primary btn-xs" data-resume-supplements
          data-wf-play="resume" data-flow-id="${stageState.workflow_run_id}" data-flow-entry="${stageState.current_entry_id}">${pendingSupps.length ? '带最新一条继续' : '继续'}</button>` :
          paused && (reason || pendingSupps.length) ? '<button type="button" class="btn btn-secondary btn-xs" data-open-workflow-view>处理当前步骤</button>' : ''}
        ${handoffBusy ? '<span class="running-explainer">等待上一项写入退出</span>' : ''}
      </div>
    `;
    if (keepOpen) runBar.querySelector('.wait-reason details')?.setAttribute('open', '');
    runBar.querySelectorAll('[data-quick-stop]').forEach((b) => {
      b.onclick = async () => {
        try {
          const runId = Number(b.dataset.runId || 0);
          await api.participantAction(state.activeChatId, b.dataset.quickStop, 'stop', runId ? { run_id: runId } : {});
          await refreshChat();
          toast(`已向 ${b.dataset.quickStop} 发送单独停止信号`);
        } catch (err) {
          toast(err.message);
        }
      };
    });
  } else {
    runBar.hidden = true;
    runBar.replaceChildren();
  }

  renderComposerControls();
}

// ==================== MULTI-MODE COMPOSER CONTROLS ====================
function syncComposerOptionsBadge() {
  const hasOverride = Boolean(
    $('once-model').value.trim() || $('once-effort').value.trim() || $('once-temp').value.trim(),
  );
  const nonDefaultMode = !state.composerTargets.length && state.composerMode !== 'soft';
  const btn = $('btn-composer-options');
  if (btn) {
    btn.classList.toggle('active', state.composerOptionsOpen);
    btn.classList.toggle('has-val', hasOverride || nonDefaultMode);
    const labels = [];
    if (nonDefaultMode) labels.push(state.composerMode === 'interrupt' ? '重议' : '旁白');
    if (hasOverride) labels.push('已覆盖');
    btn.textContent = labels.length ? `选项 · ${labels.join('/')}` : '选项';
  }
  const skillBtn = $('btn-composer-skills');
  if (skillBtn) {
    const count = (state.discussion?.skill_injections || state.chatData?.chat?.discussion?.skill_injections || []).length;
    skillBtn.disabled = !state.activeChatId;
    skillBtn.classList.toggle('has-val', count > 0);
    skillBtn.textContent = count > 0 ? `技能 · ${count}` : '技能';
  }
}

function composerInWorkflow() {
  return state.chatData?.chat?.phase === 'workflow' || state.stageActions?.phase === 'workflow' || Boolean(getActiveWorkflowRun());
}

function toggleComposerTarget(seatId) {
  const idx = state.composerTargets.indexOf(seatId);
  if (missingRecipient()) state.composerTargets = [seatId];
  else if (idx >= 0) state.composerTargets.splice(idx, 1);
  else if (composerInWorkflow()) state.composerTargets = [seatId];
  else state.composerTargets.push(seatId);
  state.composerContact = state.composerTargets.length ? false : null;
  state.composerMode = 'soft';
  if (state.composerTargets.length !== 1) {
    state.composerVisibility = 'directed';
    state.composerTask = 'direct';
  }
  applyComposerChoice();
  draftEl.focus();
}

function setComposerSingleTarget(seatId) {
  state.composerContact = false;
  state.composerMode = 'soft';
  state.composerTargets = [seatId];
  state.composerVisibility = 'directed';
  state.composerTask = 'direct';
  applyComposerChoice();
  draftEl.focus();
}

// Persist user choices only. A background repaint must never rewrite a draft.
function applyComposerChoice() {
  audienceVersion++;
  renderComposerControls();
  saveDraft();
}

function chooseAudience(all) {
  state.composerContact = all ? false : null;
  state.composerTargets = [];
  state.composerMode = 'soft';
  state.composerVisibility = 'directed';
  state.composerTask = 'direct';
  applyComposerChoice();
  draftEl.focus();
}

$('contact-target').onclick = () => chooseAudience(false);
$('ask-progress').onclick = () => {
  if (draftEl.value || getDraftAttachments().length) return;
  chooseAudience(false);
  draftEl.value = '现在进展如何？有什么阻塞，下一步做什么？';
  saveDraft();
  updateComposerState();
};

$('contact-seat').onchange = e => updateContact(e.target.value);
$('contact-edit').onclick = () => {
  const chat = state.chatData?.chat;
  if (chat?.liaison) updateContact(chat.liaison, !chat.liaison_edit);
};

async function updateContact(seat, enabled) {
  const cid = state.activeChatId;
  if (!cid || changingContact) return;
  const before = audienceVersion;
  changingContact = cid;
  $('contact-seat').disabled = true;
  updateSendButton();
  try {
    await api.coordination(cid, enabled === undefined ?
      {action:'liaison', seat} : {action:'liaison_edit', seat, enabled});
    if (cid !== state.activeChatId) return;
    await refreshChat();
    if (enabled === undefined && cid === state.activeChatId && before === audienceVersion &&
        (!seat || state.chatData?.chat.liaison === seat)) chooseAudience(false);
  } catch (err) {
    if (cid === state.activeChatId) toast(err.message);
  } finally {
    changingContact = null;
    renderComposerControls();
  }
}

function renderContactProgress() {
  if ($('contact-bar').hidden) return;
  const progress = progressText(state.chatData, state.streamBuffers, contactApprovals);
  const el = $('contact-progress');
  const mode = recipientMode(state, draftEl.value);
  const menu = $('group-continuation');
  const choices = state.stageActions?.continuations || [];
  const options = choices.map(a => `<option value="${escapeHtml(a.token)}">${escapeHtml(a.label)}</option>`).join('');
  if (menu.dataset.options !== options) {
    menu.innerHTML = options;
    menu.dataset.options = options;
  }
  menu.hidden = mode !== 'all' || state.composerMode !== 'soft' || !choices.length ||
    (choices.length === 1 && Boolean(state.stageActions?.resume_task_id));
  const chat = state.chatData?.chat;
  const edit = $('contact-edit');
  const canEdit = Boolean(chat?.liaison_edit);
  edit.hidden = mode !== 'contact' || !chat?.liaison;
  edit.disabled = Boolean(changingContact);
  if (edit.getAttribute('aria-pressed') !== String(canEdit)) {
    edit.setAttribute('aria-pressed', String(canEdit));
    edit.textContent = canEdit ? '直改已开' : '允许直改';
  }
  edit.title = canEdit ? '仅本群当前对接人可直接改小问题，沿用客户端权限。点击关闭，已开始的请求不受影响。' :
    '允许本群当前对接人在对话里直接改代码，跳过工作流。更换对接人后自动关闭。';
  const contactInfo = canEdit ? '群内可见 · 小改动可直接处理' : '群内可见 · 对接人可代你派发';
  const info = mode === 'contact' ? contactInfo : resumeOnSend() ? '发给全群 · 只带本条继续' :
    mode === 'all' ? '本条发往全群' : mode === 'seats' ? '已点名成员' : '按输入的指令发送';
  const revision = groupStartRevision();
  const label = revision ? `全群 · 启动工作流 v${revision}` : progress || info;
  if (el.textContent !== label) el.textContent = label;
  el.title = revision ? label : progress ? `${info} · ${progress}` : info;
  $('ask-progress').hidden = !progress || Boolean(draftEl.value || getDraftAttachments().length);
  $('contact-choice').classList.toggle('selected', mode === 'contact');
  $('contact-target').setAttribute('aria-pressed', String(mode === 'contact'));
}

$('group-continuation').onchange = () => {
  renderComposerControls();
  draftEl.focus();
};

function renderContactChoice(chat, participants) {
  const bar = $('contact-bar');
  bar.hidden = !state.activeProjectId || state.composerVisibility === 'private';
  if (bar.hidden) return;
  const choice = $('contact-seat');
  choice.parentElement.hidden = !chat || !participants.length;
  const options = participants.map(p => {
    const name = p.display_tag && p.display_tag !== p.id ? `${p.display_tag} · @${p.id}` : `@${p.id}`;
    return `<option value="${escapeHtml(p.id)}">${escapeHtml(name)}</option>`;
  }).join('');
  if (choice.dataset.options !== options) {
    choice.innerHTML = '<option value="">自动选择</option>' + options;
    choice.dataset.options = options;
  }
  choice.disabled = Boolean(changingContact);
  if (!changingContact || changingContact !== state.activeChatId) choice.value = chat?.liaison_id || '';
  const seat = participants.find(p => p.id === chat?.liaison);
  $('contact-target').textContent = seat ? `对接人 @${seat.display_tag || seat.id}` : '对接人';
  renderContactProgress();
}

function renderComposerControls() {
  const participants = state.chatData?.participants || [];
  const chat = state.chatData?.chat;
  const targetsBox = $('composer-targets');

  renderNativeNotice();
  const hasTargets = state.composerTargets.length > 0;
  const singleTarget = state.composerTargets.length === 1;
  const contact = !hasTargets && state.composerContact !== false && state.composerMode === 'soft';
  renderContactChoice(chat, participants);

  targetsBox.innerHTML =
    (missingRecipient() ? '<span class="target-warning" role="alert">收件人已变更，请重新选择</span>' : '') +
    `<button type="button" class="target-chip${!hasTargets && !contact ? ' selected' : ''}" data-comp-all>全群</button>` +
    participants
      .map(
        (p) =>
          `<button type="button" class="target-chip${
            state.composerTargets.includes(p.id) ? ' selected' : ''
          }" data-comp-target="${escapeHtml(p.id)}">@${escapeHtml(p.display_tag)}</button>`,
      )
      .join('');

  targetsBox.querySelector('[data-comp-all]').onclick = () => chooseAudience(true);
  targetsBox.querySelectorAll('[data-comp-target]').forEach((b) => {
    b.onclick = () => toggleComposerTarget(b.dataset.compTarget);
  });

  const modeSel = $('composer-mode');
  const visBtn = $('btn-composer-vis');
  const taskSel = $('composer-task');
  const contractBtn = $('btn-insert-contract');

  modeSel.disabled = hasTargets;
  modeSel.value = state.composerMode;
  modeSel.querySelector('[value="interrupt"]').textContent = composerInWorkflow()
    ? '保存补充并暂停当前步骤' : '中断当前并重新讨论';

  visBtn.hidden = !singleTarget;
  const isPriv = singleTarget && state.composerVisibility === 'private';
  visBtn.disabled = composerInWorkflow() && !isPriv;
  visBtn.textContent = isPriv ? '私聊' : '公开';
  visBtn.classList.toggle('active', isPriv);
  $('composer').classList.toggle('private-mode', isPriv);

  const canTask =
    singleTarget &&
    !isPriv && !composerInWorkflow() &&
    Boolean(chat?.contract_id) &&
    ['ready', 'paused', 'done'].includes(chat?.phase);
  taskSel.hidden = !canTask;
  if (chat && !canTask) state.composerTask = 'direct';
  taskSel.value = state.composerTask;

  if (contractBtn) {
    if (chat?.contract_id) {
      contractBtn.hidden = false;
      contractBtn.textContent = `引用定稿 #${chat.contract_id}`;
      contractBtn.onclick = () => {
        draftEl.value = (draftEl.value ? draftEl.value + ' ' : '') + `#${chat.contract_id} `;
        saveDraft();
        updateComposerState();
        draftEl.focus();
      };
    } else {
      contractBtn.hidden = true;
    }
  }

  syncComposerOptionsBadge();
  updateSendButton();

  if (isPriv) {
    const p = getParticipantById(state.composerTargets[0]);
    draftEl.placeholder = `私聊 ${p?.display_tag || state.composerTargets[0]}（仅双方可见）…`;
  } else if (hasTargets) {
    draftEl.placeholder = `向 ${state.composerTargets.map((id) => '@' + id).join(' ')} 公开提问…`;
  } else if (contact) {
    draftEl.placeholder = chat?.liaison_edit ? `让 @${chat.liaison} 直接改个小问题，或安排团队任务…` :
      chat?.liaison ? `和 @${chat.liaison} 商量、问进度或安排任务…` : '先和对接人聊聊…';
  } else if (state.composerMode === 'interrupt') {
    draftEl.placeholder = composerInWorkflow() ? '保存补充并暂停，稍后手动继续…' : '中断当前流程，立即按你的新意见重新讨论…';
  } else if (state.composerMode === 'note') {
    draftEl.placeholder = '写入背景材料或日志（不触发发言）…';
  } else if (groupStartRevision()) {
    draftEl.placeholder = `输入需求，按工作流 v${groupStartRevision()} 从头执行…`;
  } else if (groupDestination()) {
    draftEl.placeholder = groupDestination().target === 'discuss' ? '输入需要重新讨论的问题…' :
      groupDestination().target === 'write' ? '输入要直接修改的内容…' : '输入补充，接着当前步骤处理…';
  } else if (chat?.phase === 'awaiting_approval' || chat?.phase === 'scope_review') {
    draftEl.placeholder = '补充方案附言，或在上方卡片拍板确认…';
  } else if (chat?.review_decision) {
    draftEl.placeholder = '补充修改要求，或在审查卡选择下一步…';
  } else if (chat?.phase === 'done') {
    draftEl.placeholder = '接着上文提新要求，或 @ 一位成员…';
  } else if (state.stageActions?.resume_task_id) {
    draftEl.placeholder = '只发送这条新要求，继续当前步骤…';
  } else if (chat?.phase === 'paused' || state.stageActions?.workflow_status === 'waiting_human') {
    draftEl.placeholder = '补充说明，或选择上方操作继续…';
  } else if (getActiveRuns(state.chatData?.runs).length) {
    draftEl.placeholder = '补充当前任务，无法插话时随下一次请求带入…';
  } else {
    draftEl.placeholder = '输入需求开始讨论，或 @ 一位成员…';
  }
}

$('composer-mode').onchange = (e) => {
  state.composerMode = e.target.value;
  state.composerContact = false;
  applyComposerChoice();
};
$('composer-task').onchange = (e) => {
  state.composerTask = e.target.value;
  saveDraft();
};
$('btn-composer-vis').onclick = () => {
  state.composerVisibility = state.composerVisibility === 'private' ? 'directed' : 'private';
  applyComposerChoice();
};
$('btn-composer-skills')?.addEventListener('click', () => {
  if (state.activeChatId) void openSkillsModal();
});
$('btn-composer-attach')?.addEventListener('click', () => $('composer-file-input')?.click());
$('composer-file-input')?.addEventListener('change', (e) => {
  const input = e.currentTarget;
  if (input.files?.length) void uploadComposerFiles(Array.from(input.files));
  input.value = '';
});
$('btn-composer-library')?.addEventListener('click', () => {
  if (!state.activeProjectId) return;
  void openProjectLibraryModal(state.activeProjectId, {
    onPickForChat: (entry) => addDraftAttachment(entry),
  });
});
$('composer')?.addEventListener('dragover', (e) => {
  e.preventDefault();
  $('composer').classList.add('drag-over');
});
$('composer')?.addEventListener('dragleave', () => $('composer').classList.remove('drag-over'));
$('composer')?.addEventListener('drop', (e) => {
  e.preventDefault();
  $('composer').classList.remove('drag-over');
  if (e.dataTransfer?.files?.length) void uploadComposerFiles(Array.from(e.dataTransfer.files));
});
draftEl.addEventListener('paste', (e) => {
  const files = Array.from(e.clipboardData?.files || []);
  if (files.length) {
    e.preventDefault();
    void uploadComposerFiles(files);
  }
});
$('btn-composer-options').onclick = () => {
  state.composerOptionsOpen = !state.composerOptionsOpen;
  $('composer-options-tray').hidden = !state.composerOptionsOpen;
  syncComposerOptionsBadge();
};
$('btn-once-clear').onclick = () => {
  $('once-model').value = '';
  $('once-effort').value = '';
  $('once-temp').value = '';
  state.composerMode = 'soft';
  applyComposerChoice();
};
for (const id of onceFields) {
  $(id).oninput = () => { syncComposerOptionsBadge(); saveDraft(); };
}

// ==================== EMPTY STATE ====================
function nextSeats() {
  const data = state.chatData;
  if (!data || data.chat.id !== state.activeChatId || state.view !== 'chat') return [];
  if (pendingProjectId && pendingProjectId !== state.activeProjectId) return [];
  if (state.privateSeat) return [state.privateSeat];
  if (state.composerTargets.length) return state.composerTargets;
  if (state.composerMode === 'note') return [];
  const prefix = draftEl.value.trimStart().match(/^(?:@[\p{L}\p{N}_.-]+(?:\s+|$))+/u);
  if (prefix) return prefix[0].trim().split(/\s+/).map((id) => id.slice(1));
  if (recipientMode(state, draftEl.value) === 'contact') return data.chat.liaison ? [data.chat.liaison] : [];
  if (data.events.some((event) => event.kind !== 'delta' && event.kind !== 'reasoning_delta')) {
    return getActiveRuns(data.runs).map((run) => run.participant_id || run.actor);
  }
  const config = data.chat.discussion;
  if (!data.chat.discussion_configured) return (config?.order || []).filter((id) => data.participants.some((p) => p.id === id)).slice(0, 1);
  const seats = config.order.filter((id) => data.participants.some((p) => p.id === id && p.in_discussion)
    && (config.mode !== 'judge' || id !== config.assignments.synthesis));
  return config.mode === 'sequential' ? seats.slice(0, 1) : seats;
}

function visibleNativeIssues() {
  return nextSeats().map((id) => state.chatData.native_issues?.[id]).filter(Boolean);
}

function renderNativeNotice() {
  const notice = $('empty-native-notice');
  if (!notice || $('empty-state').hidden) return;
  const issues = [...new Map(visibleNativeIssues().map((m) => [m.account_id || m.agent_id || m.runner, m])).values()];
  notice.hidden = !issues.length;
  if (!issues.length) return;
  notice.querySelector('strong').textContent = `有 ${issues.length} 个客户端需要检查`;
  notice.querySelector('[data-native-detail]').textContent = issues.map((m) =>
    `${m.client_name || BRAND[m.runner]?.name || m.runner}：${m.detail || m.status}`).join('\n');
}

const loginCheckedAt = new Map();
async function checkVisibleLogin(minInterval = 0) {
  if (document.hidden || $('empty-state').hidden) return;
  await Promise.all(visibleNativeIssues().map(async (issue) => {
    if (!['needs_login', 'unknown', 'blocked'].includes(issue.status)) return;
    if (issue.agent_id) return; // These clients refresh their catalog after login or on an explicit request.
    const runner = state.runners.find(r => r.runner === issue.runner);
    if (!runner || runner.catalog_pending) return;
    if (runner.connection_mode === 'account' && issue.status === 'unknown') return;
    const key = issue.account_id || issue.runner;
    if (Date.now() - (loginCheckedAt.get(key) || 0) < minInterval) return;
    loginCheckedAt.set(key, Infinity);
    try {
      if (issue.account_id) {
        await api.accountCheck(issue.account_id);
        await refreshChat();
      } else {
        await updateNativeLogin(issue.runner);
      }
    } catch { /* The existing notice still provides a manual check. */ }
    finally {
      loginCheckedAt.set(key, Date.now());
    }
  }));
}

function renderEmptyState() {
  const box = $('empty-state');
  const hasEvents = (state.chatData?.events || []).some(
    (e) => e.kind !== 'delta' && e.kind !== 'reasoning_delta',
  );
  if (state.activeChatId && hasEvents) {
    box.hidden = true;
    return;
  }
  box.hidden = false;

  if (!state.activeProjectId) {
    box.innerHTML = `
      <div class="empty-icons">${state.agents.slice(0, 5).map((a) => actorBadgeHtml({id:a.id, agent_id:a.id, display_tag:a.name})).join('')}</div>
      <h2>多 Agent 讨论与代码工作台</h2>
      <p>打开已有项目或新建目录，即可让多个模型先讨论方案、拍板后再分栏写代码。</p>
      <div class="empty-starters">
        <button type="button" class="btn btn-primary" id="empty-open-folder">打开目录</button>
        <button type="button" class="btn btn-secondary" id="empty-create-proj">新建项目</button>
        <button type="button" class="btn btn-ghost" id="empty-open-hub">模型与账号</button>
      </div>
    `;
    $('empty-create-proj').onclick = () => openProjectModal(null);
    $('empty-open-folder').onclick = openProjectFolder;
    $('empty-open-hub').onclick = () => setView('hub', 'accounts');
    return;
  }

  const proj = state.projectDetails.get(state.activeProjectId);

  if (state.activeChatId && !state.chatData) {
    box.textContent = '正在打开群聊…';
    return;
  }
  const cfg = state.discussion || {};
  const participants = state.chatData?.participants || [];
  const seats = (cfg.order || participants.map(p => p.id)).map(getParticipantById).filter(p => p?.in_discussion);
  box.innerHTML = `
    <div class="empty-icons">${seats.slice(0, 5)
      .map(p => `<span class="empty-seat">${actorBadgeHtml(p)} ${escapeHtml(p.display_tag || p.id)}</span>`)
      .join('')}${seats.length > 5 ? ' +' + (seats.length - 5) : ''}</div>
    <h2>${escapeHtml(proj?.name || '项目')}</h2>
    <p>${!state.activeChatId ? '发送第一条消息，将用默认配置创建群聊。' : seats.length
      ? '可以请对接人安排任务，也可以直接发给全群。' : '还没有成员参与讨论，先选择成员或在下方点名。'}</p>
    <div id="empty-native-notice" class="empty-sync-alert" hidden>
      <div><strong></strong>
        <div data-native-detail style="margin-top:4px;color:var(--text-secondary);white-space:pre-line"></div></div>
      <button type="button" class="btn btn-secondary btn-xs" id="empty-go-hub">查看模型与账号</button>
    </div>
    ${state.activeChatId ? `<div class="empty-starters">
      <button type="button" class="starter-chip" data-open-tab="seats">调整成员</button>
      <button type="button" class="starter-chip" data-open-tab="flow">工作流与选线 ›</button>
    </div>` : ''}
  `;

  box.querySelectorAll('[data-open-tab]').forEach((btn) => {
    btn.onclick = () => {
      switchInspectorTab(btn.dataset.openTab);
      setDrawers({inspector:true});
    };
  });
  $('empty-go-hub').onclick = () => setView('hub', 'accounts');
  renderNativeNotice();
}

function renderMessageAttachmentsHtml(event, deliveriesByEvent, deliveryStatus) {
  const atts = Array.isArray(event.attachments) ? event.attachments : [];
  if (!atts.length) return '';
  const seq = event.seq || event.id;
  const evDeliveries = deliveriesByEvent?.get(Number(seq)) || [];
  return `<div class="msg-attachments">
    ${atts
      .map((a) => {
        const dBadges = attachmentReceiptBadges(evDeliveries.filter((d) => d.attachment_id === a.id), deliveryStatus);
        const sz = a.size ?? a.size_bytes;
        return `<div class="msg-att-row">
          <span class="msg-att-name" title="${escapeHtml(a.name || a.id)}">📎 ${escapeHtml(a.name || a.id)}</span>
          ${sz != null ? `<span class="mono msg-att-meta">${escapeHtml(formatBytes(sz))}</span>` : ''}
          <button type="button" class="link-btn" data-msg-att-open="${seq}:${escapeHtml(a.id)}">查看/下载</button>
          <button type="button" class="link-btn" data-msg-att-fwd="${seq}:${escapeHtml(a.id)}">转交</button>
          ${dBadges ? `<div class="att-delivery-row">${dBadges}</div>` : ''}
        </div>`;
      })
      .join('')}
  </div>`;
}

// ==================== SHARED TIMELINE RENDERING ====================
function buildEventElement(event, runById, contractId, actions, qMeta, deliveriesByEvent, deliveryStatus, recipients, withdrawal, mentions) {
  if (event.event_type === 'workflow_completed') return completionCard(event);
  const actor = String(event.author_id || event.actor || 'system');
  const tag = event.author_tag || actor;
  const seq = event.seq || event.id;
  const time = formatTime(event.created_at);
  const targets = event.target_agents || [];

  if (event.event_type === 'native_approval') {
    const el = document.createElement('article');
    el.className = 'question-card';
    el.id = `message-${seq}`;
    el.dataset.runId = String(event.run_id);
    el.innerHTML = nativeApprovalHtml(event, qMeta?.answer, runById.get(event.run_id)?.status, state.answeringQuestions.has(seq));
    return el;
  }

  if (event.event_type === 'question_deferred') {
    const el = document.createElement('div');
    el.className = 'handoff-divider';
    el.id = `message-${seq}`;
    const linked = escapeHtml(event.text || '讨论提问已转入待拍板项').replace(
      /#(\d+)/g,
      '<a href="#message-$1" data-ref="$1">#$1</a>',
    );
    el.innerHTML = `<span class="handoff-pill">${linked} · ${escapeHtml(time)}</span>`;
    return el;
  }

  if (event.event_type === 'member_takeover') {
    const el = document.createElement('div');
    el.className = 'takeover-card';
    el.id = `message-${seq}`;
    const linked = escapeHtml(event.text || '已自动由候补席位接替').replace(
      /#(\d+)/g,
      '<a href="#message-$1" data-ref="$1">#$1</a>',
    );
    el.innerHTML = `
      <div class="takeover-head">
        <span>⚡ 自动候补接替</span>
        <span class="mono">#${seq} · ${escapeHtml(time)}</span>
      </div>
      <div class="takeover-body">${linked}</div>
    `;
    return el;
  }

  if (event.event_type === 'agent_question') {
    const run = event.run_id ? runById.get(event.run_id) : null;
    const roleLabel = runLabel(run) || '提问对齐';
    const status = qMeta?.status || (run?.status === 'waiting_user' ? 'waiting' : 'ended');
    const answerEv = qMeta?.answer || null;
    const joinedSeats = qMeta?.joined || [];
    const submitting = state.answeringQuestions.has(seq);
    const cid = state.activeChatId;
    const savedDraft = state.questionDrafts.get(cid)?.get(seq) || '';
    const el = document.createElement('article');
    el.className = `question-card ${status}`;
    el.id = `message-${seq}`;
    if (event.run_id) el.dataset.runId = String(event.run_id);
    const statusPill =
      status === 'waiting'
        ? '<span class="pill proposal">待你回答</span>'
        : status === 'answered'
          ? '<span class="pill stance-agree">已回答</span>'
          : '<span class="pill">阶段已结束</span>';
    const joinedPill = joinedSeats.length
      ? `<span class="pill stance-propose" title="以下席位也在等待此题答复">同问：${joinedSeats.map((s) => escapeHtml(s)).join('、')}</span>`
      : '';
    const footHtml =
      status === 'waiting'
        ? `<form class="question-reply-form">
            <textarea class="textarea question-reply-input" rows="2" placeholder="在这里回答并恢复当前任务…">${escapeHtml(savedDraft)}</textarea>
            <div class="question-reply-foot">
              <span class="card-actor-role">回答将按 #${seq} 送回 @${escapeHtml(actor)}${
                joinedSeats.length ? ` 及同问席位（${joinedSeats.length}）` : ''
              }</span>
              <button type="submit" class="btn btn-primary btn-sm" ${submitting ? 'disabled' : ''}>${
                submitting ? '提交中…' : '回答并继续'
              }</button>
            </div>
          </form>`
        : status === 'answered' && answerEv
          ? `<div class="question-answered-box">
              <a class="mono" href="#message-${answerEv.seq || answerEv.id}" data-ref="${answerEv.seq || answerEv.id}">已回答 #${
                answerEv.seq || answerEv.id
              }</a>
              <span>${escapeHtml(answerEv.text)}</span>
            </div>`
          : `<div class="question-ended-note">阶段已结束，该提问不再恢复旧任务。</div>`;
    el.innerHTML = `
      <div class="question-card-head">
        <div class="msg-head" style="margin:0">
          ${actorBadgeHtml(actor, 'sm')}
          <span class="msg-speaker">${escapeHtml(tag)}</span>
          <span class="pill">${escapeHtml(roleLabel)}</span>
          ${statusPill}
          ${joinedPill}
          ${
            Array.isArray(run?.injected_skill_ids) && run.injected_skill_ids.length
              ? `<span class="pill" title="${escapeHtml('已送达 Skill：' + run.injected_skill_ids.join(', '))}">Skill ×${
                  run.injected_skill_ids.length
                }</span>`
              : ''
          }
        </div>
        <span class="msg-right-meta">
          <a class="msg-id-link" href="#message-${seq}">#${seq}</a>
          <span>${escapeHtml(time)}</span>
        </span>
      </div>
      <div class="question-card-body">
        <div class="md-body">${renderMarkdown(event.text)}</div>
        ${footHtml}
      </div>
    `;
    const form = el.querySelector('.question-reply-form');
    if (form) {
      const input = form.querySelector('.question-reply-input');
      input.oninput = () => {
        if (!state.questionDrafts.has(cid)) state.questionDrafts.set(cid, new Map());
        state.questionDrafts.get(cid).set(seq, input.value);
      };
      input.onkeydown = (e) => {
        if (!e.isComposing && (e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          form.requestSubmit();
        }
      };
      form.onsubmit = (e) => {
        e.preventDefault();
        void submitQuestionAnswer(actor, seq, input.value);
      };
    }
    return el;
  }

  if (event.kind === 'user' || event.kind === 'note' || event.kind === 'command' || event.kind === 'decision') {
    const el = document.createElement('article');
    el.className = 'msg-user';
    el.id = `message-${seq}`;
    const isStageAdvance = event.event_type === 'stage_advance';
    const isAddendum = event.event_type === 'proposal_addendum';
    const isApprovalNote = event.event_type === 'approval_note';
    const isQuestionAnswer = event.event_type === 'question_answer';
    const isNote = event.kind === 'note' && !isAddendum;
    const isReject = event.event_type === 'user_reject';
    const isInterject = event.event_type === 'user_interjection';
    const bubbleCls = `msg-user-bubble${isNote ? ' note-style' : ''}${isReject ? ' reject-style' : ''}${isStageAdvance ? ' advance-style' : ''}`;
    el.innerHTML = `
      <div class="${bubbleCls}">
        <div class="msg-user-meta">
          ${isStageAdvance ? '<span class="pill stance-propose">⏭ 阶段推进</span>' : ''}
          ${isAddendum ? `<span class="pill proposal">方案附言${event.proposal_version ? ` v${event.proposal_version}` : ''}</span>` : ''}
          ${isApprovalNote ? '<span class="pill proposal">拍板附言</span>' : ''}
          ${
            isQuestionAnswer
              ? `<span class="pill stance-agree">回答提问${
                  event.refs?.[0] ? ` <a href="#message-${event.refs[0]}" data-ref="${event.refs[0]}">#${event.refs[0]}</a>` : ''
                }</span>`
              : ''
          }
          ${isInterject && !deliveryStatus ? '<span class="pill">补充</span>' : ''}
          ${supplementReceiptBadges(deliveryStatus, recipients, state.chatData?.chat?.review_decision)}
          ${withdrawal}
          ${isNote ? '<span class="pill">旁白材料</span>' : ''}
          ${isReject ? `<span class="pill stance-block">❌ 否认方案 v${event.proposal_version || ''}</span>` : ''}
          ${event.event_type === 'liaison_question'
            ? `<span class="pill directed" data-contact-delivery>对接人 @${escapeHtml(targets[0])} · ${escapeHtml(deliveryStatus)}</span>`
            : mentions?.some(([, label]) => label) ? mentions.map(([seat, label]) =>
                `<span class="pill directed" data-mention-delivery="@${escapeHtml(seat)}">@${escapeHtml(seat)}${label ? ' · ' + escapeHtml(label) : ''}</span>`
              ).join('')
            : targets.length && !isQuestionAnswer ? `<span class="pill directed">→ ${targets.map((t) => '@' + escapeHtml(t)).join(' ')}</span>` : ''}
          <a class="msg-id-link mono" href="#message-${seq}">#${seq}</a>
          <span>${escapeHtml(time)}</span>
          <strong style="color:var(--text)">你</strong>
        </div>
        ${event.text ? `<div class="md-body">${renderMarkdown(event.text)}</div>` : ''}
        ${renderMessageAttachmentsHtml(event, deliveriesByEvent, deliveryStatus)}
        ${
          event.attachments?.length
            ? `<div class="msg-actions" style="justify-content:flex-end;margin-top:6px">
                <button type="button" class="btn btn-ghost btn-xs" data-msg-fwd="${seq}">转交…</button>
              </div>`
            : ''
        }
      </div>
    `;
    return el;
  }

  if (event.kind === 'control') {
    const el = document.createElement('div');
    el.className = 'control-pill-row';
    el.innerHTML = `<span class="control-pill">指令 · ${escapeHtml(event.text)} <span class="mono">${escapeHtml(time)}</span></span>`;
    return el;
  }

  if (event.kind === 'contract') {
    const el = document.createElement('article');
    const proposal = state.chatData?.proposals?.find((p) => p.contract_id === seq);
    const scope = proposal?.contract_scope || (seq === contractId && state.chatData?.chat?.scope);
    const suggested = SCOPE_LABELS[proposal?.scope];
    el.className = 'msg-agent';
    el.id = `message-${seq}`;
    el.innerHTML = `
      <span class="actor-badge tone-gpt">✓</span>
      <div style="min-width:0">
        <div class="msg-head">
          <span class="msg-speaker">已冻结定稿 · Contract v${event.proposal_version || 1}</span>
          <span class="pill contract">${SCOPE_LABELS[scope] ? `执行范围 · ${SCOPE_LABELS[scope]}` : '不可变契约'}</span>
          ${suggested && SCOPE_LABELS[scope] && proposal.scope !== scope ? `<span class="pill">提案建议 · ${suggested}</span>` : ''}
          ${proposal?.scope_event_id ? `<a class="pill" href="#message-${proposal.scope_event_id}" data-ref="${proposal.scope_event_id}">审查判定 #${proposal.scope_event_id}</a>` : ''}
          <span class="msg-right-meta">
            <a class="msg-id-link" href="#message-${seq}">#${seq}</a>
            <span>${escapeHtml(time)}</span>
          </span>
        </div>
        ${event.text ? `<div class="md-body">${renderMarkdown(event.text)}</div>` : ''}
        ${renderMessageAttachmentsHtml(event, deliveriesByEvent)}
        ${
          event.attachments?.length
            ? `<div class="msg-actions" style="justify-content:flex-end;margin-top:6px">
                <button type="button" class="btn btn-ghost btn-xs" data-msg-fwd="${seq}">转交…</button>
              </div>`
            : ''
        }
      </div>
    `;
    return el;
  }

  if (event.kind === 'message' || event.kind === 'published') {
    const run = event.run_id ? runById.get(event.run_id) : null;
    const isContract = contractId && seq === contractId;
    const isProposal = event.event_type === 'proposal' && event.proposal_version;
    const isWorkflowResult = event.event_type === 'workflow_result';
    const isPublished = event.kind === 'published';
    const roleLabel = event.event_type === 'mention_reply' ? '点名回复' : runLabel(run);
    const stance = event.stance && STANCE_META[event.stance] ? STANCE_META[event.stance] : null;
    const modelStr = run?.model_used || run?.model_requested || '';
    const effStr = run?.effort_used || run?.effort_requested || '';
    const evidence = [modelStr, effStr ? EFFORT_LABELS[effStr] || String(effStr) : ''].filter(Boolean).join(' · ');
    const evTitle = run
      ? `模型: ${run.model_used || run.model_requested || '默认'} (${run.model_source || 'default'}) | 强度: ${
          run.effort_used || run.effort_requested || 'auto'
        }${run.duration_ms ? ` | 耗时: ${(run.duration_ms / 1000).toFixed(1)}s` : ''}`
      : '';

    const el = document.createElement('article');
    el.className = 'msg-agent';
    el.id = `message-${seq}`;
    if (event.run_id) el.dataset.runId = String(event.run_id);
    el.innerHTML = `
      ${actorBadgeHtml(actor)}
      <div style="min-width:0">
        <div class="msg-head">
          <span class="msg-speaker">${escapeHtml(tag)}</span>
          ${tag === actor ? '' : `<span class="pill tag-chip">[${escapeHtml(actor)}]</span>`}
          ${event.round_no ? `<span class="pill round">R${event.round_no}</span>` : ''}
          ${roleLabel ? `<span class="pill">${escapeHtml(roleLabel)}</span>` : ''}
          ${stance ? `<span class="pill ${stance[1]}">${stance[0]}</span>` : ''}
          ${isProposal ? `<span class="pill proposal">方案 v${event.proposal_version}</span>` : ''}
          ${isWorkflowResult && run ? `<button type="button" class="pill proposal" data-show-run-process="${run.id}">查看执行过程</button>` : ''}
          ${isContract ? `<span class="pill contract">定稿契约</span>` : ''}
          ${isPublished ? `<span class="pill directed">由私聊公开</span>` : ''}
          ${
            run?.source_id && !run.workflow_entry_id && ['critique', 'judge', 'review'].includes(run.role)
              ? `<a class="pill" href="#message-${run.source_id}" data-ref="${run.source_id}">评议 #${run.source_id}</a>`
              : ''
          }
          ${
            Array.isArray(run?.supplement_ids) && run.supplement_ids.length
              ? `<span class="pill">含补充 ${run.supplement_ids
                  .map((id) => `<a href="#message-${id}" data-ref="${id}">#${id}</a>`)
                  .join(' ')}</span>`
              : ''
          }
          ${
            Array.isArray(run?.injected_skill_ids) && run.injected_skill_ids.length
              ? `<span class="pill" title="${escapeHtml('已送达 Skill：' + run.injected_skill_ids.join(', '))}">Skill ×${
                  run.injected_skill_ids.length
                }</span>`
              : ''
          }
          ${evidence ? `<span class="pill evidence" title="${escapeHtml(evTitle)}">${escapeHtml(evidence)}</span>` : ''}
          <span class="msg-right-meta">
            <a class="msg-id-link" href="#message-${seq}">#${seq}</a>
            <span>${escapeHtml(time)}</span>
          </span>
        </div>
        <div class="md-body">${renderMarkdown(isWorkflowResult ? cleanStreamText(event.text) : event.text)}</div>
        ${renderMessageAttachmentsHtml(event, deliveriesByEvent)}
        <div class="msg-actions">
          <button type="button" class="btn btn-ghost btn-xs" data-quote-seq="${seq}">引用 #${seq}</button>
          ${event.event_type === 'liaison_reply' ? `<button type="button" class="btn btn-ghost btn-xs" data-share-reply="${seq}">带给全群</button>` : ''}
          <button type="button" class="btn btn-ghost btn-xs" data-msg-fwd="${seq}">转交…</button>
          ${
            getParticipantById(actor)
              ? `<button type="button" class="btn btn-ghost btn-xs" data-reply-seat="${escapeHtml(actor)}">@${escapeHtml(
                  tag,
                )} 追问</button>`
              : ''
          }
        </div>
      </div>
    `;
    return el;
  }

  if (event.kind === 'handoff' || event.event_type === 'round_started') {
    const el = document.createElement('div');
    el.className = 'handoff-divider';
    const isRound = event.event_type === 'round_started';
    const linked = escapeHtml(event.text).replace(/#(\d+)/g, '<a href="#message-$1" data-ref="$1">#$1</a>');
    el.innerHTML = `<span class="handoff-pill${isRound ? ' round-pill' : ''}">${linked}</span>`;
    return el;
  }

  if (event.kind === 'tool' || event.kind === 'progress') {
    if (['member_status', 'supplement_delivered', 'supplement_withdrawn'].includes(event.event_type)) {
      const el = document.createElement('div');
      el.className = 'handoff-divider';
      const text = event.event_type === 'supplement_delivered'
        ? event.text.replace(/^补充已送达/, '补充已加入请求') : event.text;
      const linked = escapeHtml(text).replace(/#(\d+)/g, '<a href="#message-$1" data-ref="$1">#$1</a>');
      el.innerHTML = `<span class="handoff-pill">${linked} · ${escapeHtml(time)}</span>`;
      return el;
    }
    const details = document.createElement('details');
    details.className = 'activity-card exec-report-card';
    const firstLine = String(event.text || '').split('\n')[0].slice(0, 92);
    const isReport = event.event_type === 'exec_report';
    const directEdit = isReport && event.visibility === 'directed' && event.run_id;
    const body = directEdit ? event.text.split('\n').map(path =>
      `<a href="#" class="file-ref-link mono" data-file-path="${escapeHtml(path)}" data-run-id="${event.run_id}">${escapeHtml(path)}</a>`
    ).join('<br>') : escapeHtml(event.text || '');
    details.innerHTML = `
      <summary>
        <span class="activity-summary-left">
          ${actorBadgeHtml(actor, 'sm')}
          <span class="activity-summary-text"><strong style="color:var(--text)">${isReport ? '代码变更报告' : '执行进度'}</strong> · ${escapeHtml(firstLine)}</span>
        </span>
        <span style="display:inline-flex;align-items:center;gap:8px;flex-shrink:0">
          ${isReport && !directEdit ? `<button type="button" class="link-btn" data-open-code-view>代码实现视图 →</button>` : ''}
          <span class="mono" style="font-size:11px;color:var(--text-muted)">${escapeHtml(time)}</span>
        </span>
      </summary>
      <div class="activity-body">${body}</div>
    `;
    return details;
  }

  if (event.kind === 'error') {
    const el = document.createElement('div');
    el.className = 'error-card';
    const isAuth = /auth|not logged in|log ?in|未登录|请检查登录|认证|401|UNSUPPORTED_CLIENT|quota|额度/i.test(event.text || '');
    const seatExists = Boolean(getParticipantById(actor));
    const runAttrs = `data-seat="${escapeHtml(actor)}" data-run-id="${event.run_id}"`;
    el.innerHTML = `
      <div class="error-card-head">
        <span>${runById.get(event.run_id)?.review_action_required ? '审查需处理' : '执行出错'} · ${escapeHtml(tag)}</span>
        <span class="mono">${escapeHtml(time)}</span>
      </div>
      <div class="error-card-text">${escapeHtml(event.text || '')}</div>
      <div class="error-recovery">
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${reviewDecisionButtonsHtml(actions.reviewDecision)}
          ${isAuth ? `<button type="button" class="btn btn-secondary btn-xs" data-err-hub>打开模型与账号</button>` : ''}
          ${DIRECT_API_IMPORT && isAuth && runById.get(event.run_id)?.native_client === 'gemini' ? `<button type="button" class="btn btn-secondary btn-xs" data-err-gkey>配置 Gemini Key</button>` : ''}
          ${actions.to ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="skip" ${runAttrs} data-to="${escapeHtml(actions.to)}">交给 @${escapeHtml(actions.to)} 继续</button>`
            : seatExists && actions.retry ? `<button type="button" class="btn btn-primary btn-xs" data-run-action="retry" ${runAttrs}>重试 ${escapeHtml(tag)}</button>` : ''}
          ${seatExists && actions.skip ? `<button type="button" class="btn btn-ghost btn-xs" data-run-action="skip" ${runAttrs}>跳过本轮</button>` : ''}
        </div>
      </div>
    `;
    return el;
  }

  const el = document.createElement('div');
  const isUndelivered = event.event_type === 'undelivered_supplements';
  el.className = isUndelivered ? 'system-note undelivered-note' : 'system-note';
  const bodyHtml = isUndelivered
    ? escapeHtml(event.text || '').replace(/#(\d+)/g, '<a href="#message-$1" data-ref="$1">#$1</a>').replace(/\n/g, '<br>')
    : escapeHtml(event.text || '');
  el.innerHTML = `<div class="system-note-head">${isUndelivered ? '交付时的未送达记录' : '系统记录'} · ${escapeHtml(time)}</div><div>${bodyHtml}</div>`;
  return el;
}

function isFoldableToolEvent(ev) {
  if (ev.kind === 'tool') return true;
  if (
    ev.kind === 'progress' &&
    !DELIVERY_RECEIPTS.has(ev.event_type) &&
    ev.event_type !== 'exec_report' &&
    ev.event_type !== 'member_status' &&
    !['supplement_delivered','supplement_withdrawn'].includes(ev.event_type) &&
    ev.event_type !== 'workflow_status'
  ) {
    return true;
  }
  return false;
}

function buildWorkerActivity(group, run) {
  const cid = state.activeChatId;
  const previews = group.events.filter(e => e.worker_preview).map(e => e.worker_preview);
  const steps = workerSteps(previews.at(-1)?.last || group.events,group.runId);
  const calls = steps.filter(s => s.kind === 'tool');
  const count = previews.length ? previews.reduce((n,p) => n + p.count, 0) : calls.length;
  const last = calls.at(-1)?.receipt;
  const tool = last && parseToolEvent('',last);
  const actor = group.anchor.author_id || group.anchor.actor;
  const el = document.createElement('details');
  el.className = 'tool-bundle worker-trace';
  el.dataset.workerRun = group.runId;
  const hint = last?.command || last?.title || tool?.paths.join(', ') || Object.values(last?.arguments || {}).join(' · ') || '';
  const duration = run?.duration_ms > 0 ? ` · ${Math.ceil(run.duration_ms / 1000)} 秒` : '';
  el.innerHTML = `<summary>${actorBadgeHtml(actor,'xs')}<strong>${escapeHtml(group.anchor.author_tag || actor)} · 工作过程${count ? ' · ' + count + ' 次调用' : ''}</strong>
    <span class="worker-latest">${escapeHtml([tool?.label,hint].filter(Boolean).join(' · '))}</span>
    <small>${escapeHtml((tool?.status || '') + duration)}</small></summary>
    <div class="worker-steps"></div>`;
  el.ontoggle = async () => {
    const box = el.lastElementChild;
    if (!el.open || box.hasChildNodes()) return;
    if (!previews.length) {
      box.innerHTML = workerStepsHtml(steps,group.runId,run?.status);
      return;
    }
    box.textContent = '加载中…';
    try {
      const events = await loadRunActivity(cid, group.runId);
      if (!el.isConnected) return;
      const full = workerSteps(events, group.runId);
      box.innerHTML = workerStepsHtml(full,group.runId,run?.status);
      if (full.filter(step => step.kind === 'tool').length !== count) {
        el.querySelector('summary strong').textContent = (group.anchor.author_tag || actor) + ' · 工作过程 · ' +
          full.filter(step => step.kind === 'tool').length + ' 次调用';
      }
    } catch (error) {
      box.replaceChildren();
      if (el.isConnected) {
        el.open = false;
        toast('读取工作过程失败，' + error.message);
      }
    }
  };
  return el;
}

function buildToolBundleElement(group) {
  const details = document.createElement('details');
  details.className = 'tool-bundle';
  if (group.run_id) details.dataset.runId = String(group.run_id);
  const summary = summarizeToolEvents(group.events);
  const lastEv = group.events[group.events.length - 1];
  const time = formatTime(lastEv?.created_at);
  const rowsHtml = group.events
    .map((ev) => {
      const p = parseToolEvent(ev.text, ev.tool_receipt);
      const targetHtml = p.paths?.length
        ? p.paths
            .map(
              (fp) =>
                `<a href="#" class="file-ref-link mono" data-file-path="${escapeHtml(fp)}" ${
                  group.run_id ? `data-run-id="${group.run_id}"` : ''
                }>${escapeHtml(fp)}</a>`,
            )
            .join(' ')
        : `<span class="mono tool-bundle-target">${escapeHtml(p.status || p.target || p.raw)}</span>`;
      return `<div class="tool-bundle-row">
        <span class="mono tool-bundle-time">${escapeHtml(formatTime(ev.created_at))}</span>
        <span class="tool-bundle-op">${escapeHtml(p.label)}</span>
        <span class="tool-bundle-paths">${targetHtml}</span>
      </div>`;
    })
    .join('');

  details.innerHTML = `
    <summary>
      <span class="tool-bundle-left">
        ${actorBadgeHtml(group.actor, 'xs')}
        <span class="tool-bundle-actor">${escapeHtml(group.tag)}</span>
        <span class="tool-bundle-text">${escapeHtml(summary.headline)}</span>
        ${
          summary.files.length
            ? `<span class="tool-bundle-files mono">${escapeHtml(summary.files.slice(0, 2).join(', '))}${
                summary.files.length > 2 ? ` +${summary.files.length - 2}` : ''
              }</span>`
            : ''
        }
      </span>
      <span class="tool-bundle-right">
        <span class="tool-bundle-hint">明细 ▾</span>
        <span class="mono">${escapeHtml(time)}</span>
      </span>
    </summary>
    <div class="tool-bundle-body">${rowsHtml}</div>
  `;
  return details;
}

function updateStreamContent(card, buf) {
  const body = card.querySelector('.stream-thought-body');
  const op = card.querySelector('.stream-live-op');
  const tool = buf.lastTool;
  const operation = tool && [tool.label, tool.command || tool.target].filter(Boolean).join(' · ');
  const status = card.dataset.status;
  const text = cleanStreamText(buf.text);
  const caret = status === 'running' ? '<span class="stream-caret" aria-hidden="true"></span>' : '';
  const placeholder = status === 'queued' ? '已排队等待开始…' : status === 'stopping' ? '正在停止…'
    : status === 'approval' ? '等待确认原生权限' : operation || '等待成员回复…';
  const display = text || placeholder;
  if (body._content !== display) {
    body._content = display;
    body.innerHTML = (text ? renderMarkdown(text) : `<span class="stream-placeholder">${escapeHtml(placeholder)}</span>`) + caret;
  }
  op.hidden = !operation || !text;
  if (!op.hidden && operation !== op.title) {
    op.title = operation;
    op.textContent = '最近动作 · ' + operation;
  }
}

function renderLiveStreams() {
  const box = $('live-streams');
  const runs = state.chatData?.runs || [];
  const activeRuns = getActiveRuns(runs);
  const activeRunIds = new Set(activeRuns.map((r) => r.id));
  const waiting = new Set(waitingApprovals(state.chatData?.events || [], runs).map(e => e.run_id));

  // Prune finished stream buffers
  for (const runId of [...state.streamBuffers.keys()]) {
    if (!activeRunIds.has(runId)) {
      const done = runs.find((r) => r.id === runId && !Object.hasOwn(ACTIVE_RUN_STATUSES, r.status));
      if (done) state.streamBuffers.delete(runId);
    }
  }

  // Merge active runs with stream buffers so live thoughts always appear immediately (never showing CoT)
  const items = [];
  const seenRuns = new Set();
  for (const run of activeRuns) {
    seenRuns.add(run.id);
    const seatId = run.participant_id || run.actor;
    const seat = getParticipantById(seatId);
    const buf = state.streamBuffers.get(run.id);
    items.push({
      run_id: run.id,
      actor: seatId,
      tag: seat?.display_tag || buf?.tag || seatId,
      roleLabel: runLabel(run),
      status: waiting.has(run.id) ? 'approval' : run.status,
      text: buf?.text || '',
      lastTool: buf?.lastTool || null,
      toolCount: buf?.toolCount || 0,
    });
  }
  for (const buf of state.streamBuffers.values()) {
    if (!seenRuns.has(buf.run_id) && cleanStreamText(buf.text)) {
      items.push({
        run_id: buf.run_id,
        actor: buf.actor,
        tag: buf.tag || buf.actor,
        status: 'running',
        text: buf.text,
        lastTool: buf.lastTool || null,
        toolCount: buf.toolCount || 0,
      });
    }
  }

  if (!items.length) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }

  const atBottom = atLatest();
  box.hidden = false;
  const existing = new Map(Array.from(box.children, el => [el.dataset.streamId, el]));
  for (const b of items) {
    const id = String(b.run_id);
    const signature = JSON.stringify([b.actor,b.tag,b.status,b.roleLabel]);
    let card = existing.get(id);
    existing.delete(id);
    if (!card) {
      card = document.createElement('div');
      card.className = 'stream-card';
      card.dataset.streamId = id;
      box.append(card);
    }
    if (card._signature !== signature) {
      card._signature = signature;
      card.dataset.status = b.status;
      card.dataset.streamSeat = b.actor;
      const label = {approval:'待授权', queued:'排队中', stopping:'停止中'}[b.status] || '当前想法';
      card.innerHTML = `
        <div class="stream-card-head">
          <div style="display:flex;align-items:center;gap:8px;min-width:0;flex-wrap:wrap">
            ${actorBadgeHtml(b.actor, 'sm')}
            <strong>${escapeHtml(b.tag || b.actor)}</strong>
            ${b.roleLabel ? `<span class="pill">${escapeHtml(b.roleLabel)}</span>` : ''}
            <span class="thought-badge ${b.status === 'running' ? 'live' : ''}"><span class="status-dot ${b.status === 'running' ? 'ok pulse' : 'amber'}"></span>${label}</span>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-shrink:0">
            <button type="button" class="btn btn-ghost btn-xs" data-open-code-view>分栏查看</button>
            ${
              b.status !== 'stopping'
                ? `<button type="button" class="btn btn-danger btn-xs" data-stream-stop="${escapeHtml(b.actor)}" data-run-id="${b.run_id}">停止</button>`
                : ''
            }
          </div>
        </div>
        <div class="stream-thought-body md-body"></div>
        <div class="stream-live-op" hidden></div>`;
    }
    updateStreamContent(card, b);
  }
  for (const card of existing.values()) card.remove();

  box.querySelectorAll('[data-stream-stop]').forEach((btn) => {
    btn.onclick = async () => {
      try {
        const runId = Number(btn.dataset.runId || 0);
        await api.participantAction(state.activeChatId, btn.dataset.streamStop, 'stop', runId ? { run_id: runId } : {});
        toast(`已向 ${btn.dataset.streamStop} 发送停止信号`);
      } catch (err) {
        toast(err.message);
      }
    };
  });
  if (atBottom) scrollToLatest();
}

function renderTimeline() {
  const allEvents = state.chatData?.events || [];
  const runs = state.chatData?.runs || [];
  const contractId = state.chatData?.chat?.contract_id || null;
  const runById = new Map(runs.map((r) => [r.id, r]));
  const pending = state.stageActions?.pending_supplements || [];
  const ledger = state.stageActions?.supplement_deliveries;
  const deliveryFor = supplementDeliveryIndex(runs, pending, contractId, composerInWorkflow(), ledger);
  const recipients = supplementRecipients(runs, ledger, pending);
  const withdrawals = new Map((ledger || []).map(item => [item.id, supplementWithdrawalButton(item)]));
  const contactStatus = contactDeliveries(allEvents, runs, contactApprovals);
  const mentionStatus = mentionDeliveries(allEvents, runs, contactApprovals);
  const activeRunIds = new Set(getActiveRuns(runs).map((r) => r.id));

  // Rebuild live stream buffers for still-running turns from snapshot delta events (never reasoning_delta!)
  const snapBuffers = new Map();
  for (const ev of allEvents) {
    if (!ev.run_id || !activeRunIds.has(ev.run_id)) continue;
    if (ev.kind === 'delta') {
      const b = snapBuffers.get(ev.run_id) || {
        run_id: ev.run_id,
        actor: ev.author_id || ev.actor,
        tag: ev.author_tag || ev.actor,
        text: '',
        lastTool: null,
        toolCount: 0,
      };
      b.text += ev.text || '';
      snapBuffers.set(ev.run_id, b);
    } else if (isFoldableToolEvent(ev)) {
      const b = snapBuffers.get(ev.run_id) || {
        run_id: ev.run_id,
        actor: ev.author_id || ev.actor,
        tag: ev.author_tag || ev.actor,
        text: '',
        lastTool: null,
        toolCount: 0,
      };
      b.lastTool = parseToolEvent(ev.text, ev.tool_receipt);
      b.toolCount += 1;
      snapBuffers.set(ev.run_id, b);
    }
  }
  for (const [rid, buf] of snapBuffers) {
    const existing = state.streamBuffers.get(rid);
    if (!existing) {
      state.streamBuffers.set(rid, buf);
    } else {
      if (buf.text.length >= existing.text.length) existing.text = buf.text;
      if (buf.toolCount >= (existing.toolCount || 0)) {
        existing.toolCount = buf.toolCount;
        existing.lastTool = buf.lastTool;
      }
    }
  }

  // Group question_joined onto the original agent_question card (via refs[0])
  const joinedByQuestion = new Map();
  for (const ev of allEvents) {
    if (ev.event_type === 'question_joined' && Array.isArray(ev.refs) && ev.refs.length) {
      const targetSeq = Number(ev.refs[0]);
      const seatLabel = ev.author_tag || (ev.author_id || ev.actor ? `@${ev.author_id || ev.actor}` : '');
      if (seatLabel) {
        const list = joinedByQuestion.get(targetSeq) || [];
        if (!list.includes(seatLabel)) list.push(seatLabel);
        joinedByQuestion.set(targetSeq, list);
      }
    }
  }

  const deliveriesByEvent = new Map();
  for (const d of state.chatData?.attachment_deliveries || []) {
    const key = Number(d.event_id);
    if (!deliveriesByEvent.has(key)) deliveriesByEvent.set(key, []);
    deliveriesByEvent.get(key).push({...d, run_status: d.run_status || runById.get(d.run_id)?.status});
  }

  // Group consecutive background tool/progress events into compact single-line bundles
  const visibleEvents = new Set(chatTimelineEvents(allEvents, runs));
  const groups = new Map();
  for (const ev of allEvents) {
    if (!isWorkerEvent(ev)) continue;
    let group = groups.get(ev.run_id);
    if (!group) {
      group = {runId:ev.run_id, events:[], anchor:null};
      groups.set(ev.run_id, group);
    }
    group.events.push(ev);
    if (!group.anchor && ev.kind === 'tool') group.anchor = ev;
  }
  const renderItems = [];
  for (const ev of allEvents) {
    const seq = ev.seq || ev.id;
    const group = groups.get(ev.run_id);
    if (group?.anchor === ev) renderItems.push({type:'worker', key:'worker:'+ev.run_id, group});
    if (!visibleEvents.has(ev) || (group?.anchor && (ev.kind === 'tool' || ev.event_type === 'progress'))) continue;
    if (isFoldableToolEvent(ev)) {
      const actor = String(ev.author_id || ev.actor || 'system');
      const tag = ev.author_tag || getParticipantById(actor)?.display_tag || actor;
      const prev = renderItems[renderItems.length - 1];
      if (prev && prev.type === 'tool_bundle' && prev.actor === actor && prev.run_id === ev.run_id) {
        prev.events.push(ev);
      } else {
        renderItems.push({
          type: 'tool_bundle',
          key: `bundle:${seq}`,
          actor,
          tag,
          run_id: ev.run_id,
          events: [ev],
        });
      }
    } else {
      renderItems.push({ type: 'event', key: `ev:${seq}`, event: ev });
    }
  }

  const nextKeys = new Set(renderItems.map((item) => item.key));
  let changed = false;
  for (const [key, cached] of [...state.eventNodes.entries()]) {
    if (!nextKeys.has(key)) {
      cached.el.remove();
      state.eventNodes.delete(key);
      changed = true;
    }
  }

  const atBottom = atLatest();
  const answerByQuestion = new Map();
  for (const ev of allEvents) {
    if (['question_answer', 'native_approval_answer'].includes(ev.event_type) && Array.isArray(ev.refs) && ev.refs.length) {
      answerByQuestion.set(ev.refs[0], ev);
    }
  }
  let nextChild = timelineEl.firstElementChild;
  for (const item of renderItems) {
    let sig;
    let build;
    if (item.type === 'worker') {
      const {runId, events} = item.group;
      const run = runById.get(runId);
      sig = JSON.stringify([events.length, events.at(-1).seq || events.at(-1).id, run?.status, run?.duration_ms]);
      build = () => buildWorkerActivity(item.group, run);
    } else if (item.type === 'tool_bundle') {
      sig = JSON.stringify([
        'bundle',
        item.actor,
        item.tag,
        item.events.map((e) => [e.seq || e.id, e.text, e.tool_receipt || null]),
      ]);
      build = () => buildToolBundleElement(item);
    } else {
      const ev = item.event;
      const seq = ev.seq || ev.id;
      const run = ev.run_id ? runById.get(ev.run_id) : null;
      const actions = ev.kind === 'error' ? runActions(run) : null;
      const deliveryStatus = contactStatus.get(seq) || deliveryFor(ev);
      const withdrawal = deliveryStatus === 'pending' ? withdrawals.get(seq) || '' : '';
      const nativeApproval = ev.event_type === 'native_approval';
      const qAnswer = answerByQuestion.get(seq) || null;
      const qJoined = ev.event_type === 'agent_question' ? joinedByQuestion.get(Number(seq)) || [] : [];
      const qStatus =
        ev.event_type === 'agent_question'
          ? run?.status === 'waiting_user'
            ? 'waiting'
            : qAnswer || run?.status === 'answered'
              ? 'answered'
              : 'ended'
          : null;
      const qSubmitting = state.answeringQuestions.has(seq);
      const evDeliveries = deliveriesByEvent.get(Number(seq)) || [];
      sig = JSON.stringify([
        ev.kind,
        ev.event_type,
        ev.actor,
        ev.author_tag,
        ev.text,
        ev.stance,
        ev.round_no,
        ev.proposal_version,
        ev.attachments || null,
        evDeliveries.map((d) => [d.attachment_id, d.participant_id, d.run_id, d.status, d.run_status, d.error || d.detail]),
        seq === contractId,
        deliveryStatus,
        mentionStatus.get(seq),
        recipients.get(seq),
        withdrawal,
        deliveryStatus === 'pending' && Boolean(state.chatData?.chat?.review_decision),
        qStatus,
        qJoined,
        qAnswer?.id || null,
        qSubmitting,
        nativeApproval && [ev.native_approval, run?.status],
        run?.model_used,
        run?.effort_used,
        run?.role,
        run?.workflow_entry_id,
        run?.workflow_node_name,
        run?.source_id,
        run?.supplement_ids,
        run?.injected_skill_ids,
        actions,
      ]);
      build = () =>
        buildEventElement(
          ev,
          runById,
          contractId,
          actions,
          qStatus || nativeApproval ? { status: qStatus, answer: qAnswer, joined: qJoined } : null,
          deliveriesByEvent,
          deliveryStatus,
          recipients.get(seq),
          withdrawal,
          mentionStatus.get(seq),
        );
    }

    const prev = state.eventNodes.get(item.key);
    if (prev) {
      if (prev.el === nextChild) nextChild = nextChild.nextElementSibling;
      else timelineEl.insertBefore(prev.el, nextChild);
    }
    if (prev?.sig === sig) continue;
    const nextEl = build();
    const ev = item.event;
    if (ev && ['user','note','decision','command','message','published','contract','error'].includes(ev.kind)) {
      const actor = String(ev.author_id || ev.actor);
      nextEl.dataset.seq = ev.seq || ev.id;
      nextEl.id = 'message-' + nextEl.dataset.seq;
      nextEl.dataset.author = actor;
      nextEl.dataset.authorName = actor === 'user' ? '我' : ev.author_tag || actor;
    }
    if (prev) {
      if (prev.el.tagName === 'DETAILS' && prev.el.open && nextEl.tagName === 'DETAILS') nextEl.open = true;
      if (item.type === 'worker' && nextEl.open) {
        nextEl.ontoggle();
        const opened = new Set(Array.from(prev.el.querySelectorAll('[data-worker-call][open]'), d => d.dataset.workerCall));
        for (const call of nextEl.querySelectorAll('[data-worker-call]')) call.open = opened.has(call.dataset.workerCall);
      }
      prev.el.replaceWith(nextEl);
    } else {
      timelineEl.insertBefore(nextEl, nextChild);
    }
    state.eventNodes.set(item.key, { sig, el: nextEl });
    changed = true;
  }

  renderLiveStreams();
  renderDecisionGate();
  renderEmptyState();
  if (changed && atBottom) scrollToLatest();
  if (changed) timelineNav.refresh();
}

// ==================== PROPOSAL APPROVAL / REJECTION GATE & MERGE CONFLICT ====================
const gateDrafts = new Map(), pendingDecisions = new Set();
function renderDecisionGate() {
  const gateBox = $('decision-gate');
  const mergeBox = $('merge-banner');
  const chat = state.chatData?.chat;
  const proposals = state.chatData?.proposals || [];

  // Merge conflict banner or Delivery undelivered-supplements banner
  const pendingSupps = state.stageActions?.pending_supplements || [];
  const continueActions = (state.stageActions?.actions || []).filter((a) => a.target === 'continue_owner');
  if (chat?.phase === 'merge_conflict') {
    mergeBox.hidden = false;
    mergeBox.innerHTML = `
      <div class="gate-card conflict">
        <div class="gate-head">
          <div class="gate-title">本地合并未完成</div>
          <button type="button" class="btn btn-primary btn-sm" id="btn-merge-continue">重试合并</button>
        </div>
        <div class="gate-body" style="font-size:12.5px;color:var(--text-secondary)">
          请核对上方列出的路径。席位间冲突在暂存工作树解决并提交。本地文件也有修改时，请保留双方改动，让冲突文件与暂存工作树的提交一致后重试。
        </div>
      </div>
    `;
    mergeBox.querySelector('#btn-merge-continue').onclick = async (e) => {
      e.target.disabled = true;
      try {
        await api.mergeExecution(state.activeChatId);
        await refreshChat();
        toast('合并完成');
      } catch (err) {
        toast(err.message);
        e.target.disabled = false;
      }
    };
  } else if (chat?.phase === 'done' && pendingSupps.length) {
    const {workflow_run_id:wid,current_entry_id} = state.stageActions;
    const blocks = new Map();
    if (wid) {
      for (const note of pendingSupps) {
        const node = note.node_id || '';
        if (!blocks.has(node)) blocks.set(node, new Set());
        for (const seat of note.targets) blocks.get(node).add('@' + seat);
      }
    }
    mergeBox.hidden = false;
    mergeBox.innerHTML = `
      <div class="gate-card undelivered">
        <div class="gate-head">
          <div class="gate-title">📌 交付时仍有 ${pendingSupps.length} 条补充待投递</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${Array.from(blocks, ([node, owners]) => !node && owners.size
              ? `<span class="pill stance-refine">${escapeHtml(Array.from(owners).join('、'))} 未分配工作流步骤</span>`
              : `<button type="button" class="btn btn-ok btn-sm"
              data-delivery-node="${escapeHtml(node)}">交给${escapeHtml(Array.from(owners).join('、') || '当前块')}继续</button>`).join('')}
            ${continueActions
              .map(
                (action) =>
                  `<button type="button" class="btn btn-ok btn-sm" data-delivery-token="${escapeHtml(action.token)}"${
                    state.advancingToken ? ' disabled' : ''
                  }>${escapeHtml(state.advancingToken === action.token ? '提交中…' : action.label)}</button>`,
              )
              .join('')}
          </div>
        </div>
        <div class="gate-body" style="font-size:12.5px">
          <div class="gate-addenda-list">
            ${pendingSupplementsHtml(state.stageActions, chat, true)}
          </div>
        </div>
      </div>
    `;
    mergeBox.querySelectorAll('[data-delivery-token]').forEach((b) => {
      b.onclick = () => {
        const action = continueActions.find((a) => a.token === b.dataset.deliveryToken);
        if (action) void submitStageAdvance(action);
      };
    });
    mergeBox.querySelectorAll('[data-delivery-node]').forEach((b) => {
      b.onclick = async () => {
        const node = b.dataset.deliveryNode;
        const ids = pendingSupps.filter((m) => (m.node_id || '') === node).map((m) => '#' + m.id);
        b.disabled = true;
        try {
          await submitWorkflowAction({action:'followup', ...(node ? {target:'node', node_id:node} : {target:'current'}),
            note:'继续处理原席位尚未收到的补充 ' + ids.join('、')}, {id:wid, current_entry_id});
        } finally {
          b.disabled = false;
        }
      };
    });
  } else {
    mergeBox.hidden = true;
    mergeBox.innerHTML = '';
  }

  // Pending Proposal Gate
  const pending = chat?.phase === 'awaiting_approval' ? proposals.find((p) => p.status === 'pending') : null;
  if (chat && gateDrafts.get(chat.id)?.version !== pending?.version) gateDrafts.delete(chat.id);
  if (!pending) {
    gateBox.oninput = null;
    gateBox.hidden = true;
    gateBox.dataset.renderedVer = '';
    gateBox.innerHTML = '';
    return;
  }
  const addenda = pending.addenda || [];
  const notesText = addenda.map((n) => n.text).join('\n');
  const rawManual = pending.user_addendum || '';
  const manualAddendum =
    rawManual === notesText
      ? ''
      : notesText && rawManual.startsWith(notesText + '\n')
        ? rawManual.slice(notesText.length + 1)
        : rawManual;
  const renderAddendaBlock = (box) => {
    const wrap = box.querySelector('#gate-addenda-wrap');
    if (!wrap) return;
    if (!addenda.length) {
      wrap.hidden = true;
      wrap.innerHTML = '';
      return;
    }
    wrap.hidden = false;
    wrap.innerHTML = `
      <div class="gate-sec-title">已附加的补充说明（一次确认将随定稿一起送达）</div>
      <div class="gate-addenda-list">
        ${addenda
          .map(
            (n) =>
              `<div class="gate-addenda-item"><a class="mono" href="#message-${n.id}" data-ref="${n.id}">#${n.id}</a><span>${escapeHtml(n.text)}</span></div>`,
          )
          .join('')}
      </div>
    `;
  };
  const decision = chat.id + ':' + pending.version;
  const syncGateAlignBtn = (box) => {
    const btn = box.querySelector('#gate-align-btn');
    if (!btn) return;
    const align = state.stageActions?.alignment;
    const alignActive = (state.chatData?.runs || []).some(
      (r) => r.role === 'alignment' && ['queued', 'running', 'stopping', 'waiting_user'].includes(r.status),
    );
    if (align) {
      btn.hidden = false;
      btn.disabled = Boolean(state.aligningToken) || pendingDecisions.has(decision);
      btn.textContent = state.aligningToken === align.token ? '对齐请求中…' : '请审查席位对齐想法';
      btn.title = `由 @${align.seat} 核对方案 v${pending.version} 与已有附言的歧义，仍由你确认`;
      btn.onclick = () => void submitAlignment(align);
    } else if (alignActive) {
      btn.hidden = false;
      btn.disabled = true;
      btn.textContent = '审查席位对齐中…';
      btn.onclick = null;
    } else {
      btn.hidden = true;
      btn.onclick = null;
    }
  };
  const attempt = state.chatData.runs.findLast((r) => r.role === 'scope_review' && r.source_id === pending.event_id);
  const key = `${chat.id}:v${pending.version}:${attempt?.id || 0}`;
  if (gateBox.dataset.renderedVer === key && !gateBox.hidden) {
    renderAddendaBlock(gateBox);
    syncGateAlignBtn(gateBox);
    const addInput = gateBox.querySelector('#gate-addendum');
    if (addInput && document.activeElement !== addInput && addInput.dataset.dirty !== '1') {
      addInput.value = manualAddendum;
      addInput.dataset.initial = manualAddendum;
    }
    gateBox.querySelector('#gate-scope').onchange();
    return;
  }
  gateBox.dataset.renderedVer = key;
  gateBox.hidden = false;

  const approvalText = pending.approval_text ?? pending.summary_text ?? '';
  const sec = pending.sections && typeof pending.sections === 'object' ? pending.sections : null;
  const suggested = SCOPE_LABELS[pending.scope];
  const formatSectionValue = (v) => {
    if (v === null || v === undefined || v === '') {
      return '<span style="color:var(--text-muted)">无</span>';
    }
    if (typeof v === 'string') return renderMarkdown(v);
    if (typeof v === 'number' || typeof v === 'boolean') return `<span>${escapeHtml(String(v))}</span>`;
    if (Array.isArray(v)) {
      if (!v.length) return '<span style="color:var(--text-muted)">无</span>';
      return `<ul class="gate-sec-list">${v.map((item) => `<li>${formatSectionValue(item)}</li>`).join('')}</ul>`;
    }
    if (typeof v === 'object') {
      const entries = Object.entries(v);
      if (!entries.length) return '<span style="color:var(--text-muted)">无</span>';
      return `<div class="gate-sec-kv">${entries
        .map(
          ([k, val]) => `<div class="gate-sec-kv-row">
            <strong class="gate-sec-k">${escapeHtml(k)}</strong>
            <div class="gate-sec-v">${formatSectionValue(val)}</div>
          </div>`,
        )
        .join('')}</div>`;
    }
    return escapeHtml(String(v));
  };

  const bodyHtml = sec
    ? `<div class="gate-sections">
        <div class="gate-sec"><div class="gate-sec-title">已形成方案（consensus）</div><div class="md-body">${formatSectionValue(sec.consensus)}</div></div>
        <div class="gate-sec"><div class="gate-sec-title">分歧与取舍（conflicts）</div><div class="md-body">${formatSectionValue(sec.conflicts)}</div></div>
        <div class="gate-sec"><div class="gate-sec-title">建议分工（assignments）</div><div class="md-body">${formatSectionValue(sec.assignments)}</div></div>
        <div class="gate-sec"><div class="gate-sec-title">待拍板项（questions）</div><div class="md-body">${formatSectionValue(sec.questions)}</div></div>
      </div>
      ${
        pending.summary_text
          ? `<details class="clean-fold" style="margin-top:8px">
              <summary>查看提案原文（summary_text）</summary>
              <div class="clean-fold-body md-body">${renderMarkdown(pending.summary_text)}</div>
            </details>`
          : ''
      }`
    : `<div class="md-body">${renderMarkdown(approvalText)}</div>`;

  gateBox.innerHTML = `
    <div class="gate-card">
      <div class="gate-head">
        <div class="gate-title">
          <span>📋 讨论已收敛 · 方案 Proposal v${pending.version} 待你拍板</span>
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          <label for="gate-scope" style="font-size:11.5px;color:var(--text-secondary)">开发范围</label>
          <select id="gate-scope" class="mini-select">
            <option value="auto">自动</option>
            ${Object.entries(SCOPE_LABELS).map(([value, name]) => `<option value="${value}">${name}</option>`).join('')}
          </select>
        </div>
      </div>
      <div class="gate-body">
        <div id="gate-scope-note" class="ins-label" aria-live="polite"></div>
        ${bodyHtml}
        <div id="gate-addenda-wrap" class="gate-addenda" hidden></div>
        <div class="gate-addendum-box">
          <label class="ins-label" for="gate-addendum">拍板附言（可选，用于确定待拍板问题，确认后与正文及上方补充合并定稿）</label>
          <textarea id="gate-addendum" class="textarea" rows="2" style="margin-top:5px" placeholder="在这里补充说明，或在下方选「全群」后发送…">${escapeHtml(manualAddendum)}</textarea>
        </div>
        <div id="gate-edit-wrap" hidden>
          <label class="ins-label" for="gate-edit-text">直接微调方案正文（确认后作为冻结定稿）</label>
          <textarea id="gate-edit-text" class="textarea" rows="6" style="margin-top:5px">${escapeHtml(approvalText)}</textarea>
        </div>
      </div>
      <div class="gate-actions">
        <div class="gate-btn-row">
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-ok btn-sm" id="gate-approve-go">✓ 确认并进入代码写入</button>
            <button type="button" class="btn btn-secondary btn-sm" id="gate-align-btn" hidden>请审查席位对齐想法</button>
            <button type="button" class="btn btn-secondary btn-sm" id="gate-approve-hold">仅冻结定稿（暂不写代码）</button>
            <button type="button" class="btn btn-ghost btn-sm" id="gate-toggle-edit">✏️ 编辑正文</button>
          </div>
          <button type="button" class="btn btn-danger btn-sm" id="gate-toggle-reject">✕ 否认并打回重议</button>
        </div>
        <div id="gate-reject-box" class="gate-reject-box" hidden>
          <textarea id="gate-reject-note" class="textarea" rows="2" placeholder="写明驳回理由与修改方向，将带 [user:reject] 标签打回讨论场入口…"></textarea>
          <div class="gate-btn-row">
            <label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer">
              <input id="gate-reject-fresh" type="checkbox" />
              推倒重来（忽略旧方案上下文并重建会话）
            </label>
            <button type="button" class="btn btn-danger btn-sm" id="gate-reject-submit">提交否认并开启新讨论</button>
          </div>
        </div>
      </div>
    </div>
  `;

  const draft = gateDrafts.get(chat.id);
  let edited = Boolean(draft?.edited);
  renderAddendaBlock(gateBox);
  syncGateAlignBtn(gateBox);
  const scopeSelect = gateBox.querySelector('#gate-scope');
  if (pending.scope && SCOPE_LABELS[pending.scope] && !state.discussion?.auto_scope) {
    scopeSelect.value = pending.scope;
  }
  const addendumInput = gateBox.querySelector('#gate-addendum');
  const editInput = gateBox.querySelector('#gate-edit-text');
  const rejectInput = gateBox.querySelector('#gate-reject-note');
  const rejectBox = gateBox.querySelector('#gate-reject-box');
  const editBox = gateBox.querySelector('#gate-edit-wrap');
  if (draft) {
    if (draft.scope) scopeSelect.value = draft.scope;
    addendumInput.value = draft.addendum ?? manualAddendum;
    editInput.value = draft.body ?? approvalText;
    rejectInput.value = draft.note;
    editBox.hidden = !edited;
    rejectBox.hidden = !draft.rejecting;
  }
  addendumInput.dataset.initial = manualAddendum;
  addendumInput.oninput = () => {
    addendumInput.dataset.dirty = addendumInput.value !== addendumInput.dataset.initial ? '1' : '';
  };
  addendumInput.oninput();
  // Keep edits within this proposal. Never restore the destructive "fresh" checkbox.
  gateBox.oninput = () => gateDrafts.set(chat.id, {
    version: pending.version, scope: scopeSelect.value, edited, rejecting: !rejectBox.hidden,
    body: editInput.value === approvalText ? undefined : editInput.value,
    addendum: addendumInput.dataset.dirty ? addendumInput.value : undefined, note: rejectInput.value,
  });
  const updateScopeNote = () => {
    const scope = scopeSelect.value;
    const reviewer = state.chatData.chat.discussion?.assignments?.review;
    const reviewerName = reviewer ? `@${reviewer}` : '审查席位';
    scopeSelect.options[0].textContent = `自动（由 ${reviewerName} 判定）`;
    const decision = scope === 'auto' ? `由 ${reviewerName} 判定执行范围` : `按所选范围执行：${SCOPE_LABELS[scope]}`;
    gateBox.querySelector('#gate-scope-note').textContent = suggested ? `提案建议${suggested}。${decision}。` : `提案未指定范围。${decision}。`;
    const goBtn = gateBox.querySelector('#gate-approve-go');
    if (goBtn) {
      goBtn.textContent =
        scope === 'auto'
          ? '✓ 确认并交审查席位判定范围'
          : scope === 'frontend'
            ? '✓ 确认并开始前端'
            : '✓ 确认并开始后端';
    }
  };
  scopeSelect.onchange = updateScopeNote;
  updateScopeNote();
  gateBox.querySelector('#gate-toggle-edit').onclick = () => {
    edited = !edited;
    editBox.hidden = !edited;
    gateBox.oninput();
  };
  gateBox.querySelector('#gate-toggle-reject').onclick = () => {
    rejectBox.hidden = !rejectBox.hidden;
    gateBox.oninput();
    if (!rejectBox.hidden) rejectInput.focus();
  };

  const syncBusy = () => {
    if (gateBox.dataset.renderedVer !== key) return;
    syncGateAlignBtn(gateBox);
    for (const el of gateBox.querySelectorAll('textarea, select, input, button:not(#gate-align-btn)')) {
      el.disabled = pendingDecisions.has(decision);
    }
  };
  syncBusy();
  const decide = async (submit, success) => {
    if (pendingDecisions.has(decision) || state.activeChatId !== chat.id) return;
    pendingDecisions.add(decision);
    syncBusy();
    try {
      const result = await submit();
      if (gateDrafts.get(chat.id)?.version === pending.version) gateDrafts.delete(chat.id);
      if (state.activeChatId !== chat.id || gateBox.dataset.renderedVer !== key) return;
      gateBox.dataset.renderedVer = '';
      success(result);
      await refreshChat();
    } catch (err) {
      if (state.activeChatId === chat.id) toast(err.message);
    } finally {
      pendingDecisions.delete(decision);
      syncBusy();
    }
  };
  const doApprove = (start) => {
    const scope = scopeSelect.value;
    const payload = { scope, start };
    const text = editInput.value;
    if (edited && text !== approvalText) payload.text = text;
    const nextAddendum = addendumInput.value.trim();
    if (nextAddendum !== (addendumInput.dataset.initial || '').trim()) payload.addendum = nextAddendum;
    return decide(() => api.approveProposal(chat.id, pending.version, payload), result => {
      if (start) setWorkspaceMode('code');
      toast(result.phase === 'scope_review' ? `已交给 @${result.reviewer} 判定开发范围`
        : start ? `已确认方案 v${pending.version}，进入代码写入阶段` : `方案 v${pending.version} 已冻结为定稿`);
    });
  };
  gateBox.querySelector('#gate-approve-go').onclick = () => void doApprove(true);
  gateBox.querySelector('#gate-approve-hold').onclick = () => void doApprove(false);

  gateBox.querySelector('#gate-reject-submit').onclick = () => {
    const note = rejectInput.value.trim();
    if (!note) {
      toast('请填写驳回意见，告诉各 Agent 需要怎么改');
      return;
    }
    const fresh = gateBox.querySelector('#gate-reject-fresh').checked;
    return decide(() => api.rejectProposal(chat.id, pending.version, { note, fresh }), () => {
      toast(`已否认方案 v${pending.version}，带意见打回讨论场`);
    });
  };
}

const withdrawing = new Set();
async function withdrawSupplement(seq) {
  const cid = state.activeChatId;
  const stage = state.stageActions;
  const note = stage?.pending_supplements?.find(m => m.id === seq);
  if (!note || withdrawing.has(seq)) return;
  const scope = [note.node_name, ...(note.targets || []).map(id => '@' + id)].filter(Boolean).join(' · ');
  const confirmed = await confirmAction(`撤回补充 #${seq}？`,
    `只撤回${scope ? '「' + scope + '」' : ''}尚未投递的部分。已发出的请求会继续执行，聊天记录和已有回复会保留。`,
    '撤回待投递部分');
  if (!confirmed || state.activeChatId !== cid) return;
  withdrawing.add(seq);
  try {
    await api.withdrawSupplement(cid, seq, stage.workflow_run_id);
    if (state.activeChatId === cid) toast(`已撤回 #${seq} 尚未投递的部分`);
  } catch (err) {
    if (state.activeChatId === cid) toast(err.message);
  } finally {
    withdrawing.delete(seq);
    if (state.activeChatId === cid) await refreshChat();
  }
}

// ==================== GLOBAL DELEGATED CLICK HANDLERS ====================
document.addEventListener('click', (e) => {
  const withdrawal = e.target.closest('button[data-withdraw-supplement]');
  if (withdrawal) return void withdrawSupplement(Number(withdrawal.dataset.withdrawSupplement));
  const processLink = e.target.closest('button[data-show-run-process]');
  if (processLink) return openCodeRun(Number(processLink.dataset.showRunProcess));
  const settings = e.target.closest('button[data-seat-permissions], button[data-permission-seats]');
  if (settings) {
    if (settings.hasAttribute('data-permission-seats')) chooseNativePermissions(JSON.parse(settings.dataset.permissionSeats));
    else void openNativePermissions(settings.dataset.seatPermissions);
    return;
  }
  const choice = e.target.closest('button[data-native-choice]');
  if (choice) {
    const card = choice.closest('.question-card');
    if (!card || choice.disabled) return;
    for (const btn of card.querySelectorAll('[data-native-choice]')) btn.disabled = true;
    void submitQuestionAnswer(choice.dataset.nativeSeat, Number(choice.dataset.nativeQuestion), choice.dataset.nativeChoice, true);
    return;
  }
  const fileRef = e.target.closest('[data-file-path]');
  if (fileRef) {
    e.preventDefault();
    const path = fileRef.dataset.filePath;
    const runIdStr = fileRef.dataset.runId || fileRef.closest('[data-run-id]')?.dataset.runId || '';
    void openFilePreview({ path, runId: runIdStr ? Number(runIdStr) : undefined });
    return;
  }
  const attOpen = e.target.closest('[data-msg-att-open]');
  if (attOpen && state.activeChatId) {
    const [seqStr, attId] = attOpen.dataset.msgAttOpen.split(':');
    const ev = (state.chatData?.events || []).find((x) => String(x.seq || x.id) === seqStr);
    const att = ev?.attachments?.find((a) => a.id === attId);
    if (att) {
      openAttachmentPreviewModal({
        url: api.chatAttachmentUrl(state.activeChatId, att.id, { event_id: Number(seqStr) }),
        name: att.name,
        mime: att.mime,
        size: att.size ?? att.size_bytes ?? null,
        sha256: att.sha256 || null,
      });
    }
    return;
  }
  const attFwd = e.target.closest('[data-msg-att-fwd]');
  if (attFwd) {
    const [seqStr, attId] = attFwd.dataset.msgAttFwd.split(':');
    const ev = (state.chatData?.events || []).find((x) => String(x.seq || x.id) === seqStr);
    if (ev) {
      openForwardModal({
        chatId: state.activeChatId,
        event: ev,
        preselectedIds: [attId],
        onForwarded: () => refreshChat(),
      });
    }
    return;
  }
  const msgFwd = e.target.closest('[data-msg-fwd]');
  if (msgFwd) {
    const ev = (state.chatData?.events || []).find((x) => String(x.seq || x.id) === msgFwd.dataset.msgFwd);
    if (ev) {
      openForwardModal({
        chatId: state.activeChatId,
        event: ev,
        onForwarded: () => refreshChat(),
      });
    }
    return;
  }
  const copyCode = e.target.closest('[data-copy-code]');
  if (copyCode) {
    const code = copyCode.closest('.code-block')?.querySelector('pre code')?.textContent || '';
    void copyText(code, '已复制代码');
    return;
  }
  if (e.target.closest('[data-open-code-view]')) {
    e.preventDefault();
    setWorkspaceMode('code');
    return;
  }
  if (e.target.closest('[data-open-workflow-view]')) {
    e.preventDefault();
    setWorkspaceMode('workflow');
    return;
  }
  const stopSelection = e.target.closest('[data-stop-selection]');
  if (stopSelection) {
    e.preventDefault();
    const cid = state.activeChatId;
    stopSelection.disabled = true;
    api.participantAction(cid, stopSelection.dataset.seat, 'stop', {run_id:Number(stopSelection.dataset.stopSelection)})
      .catch(err => toast(err.message))
      .finally(() => {
        stopSelection.disabled = false;
        if (cid === state.activeChatId) void refreshWorkflowRun(cid);
      });
    return;
  }
  const mergeReview = e.target.closest('[data-wf-merge-review]');
  if (mergeReview) { e.preventDefault(); openWorkflowMergeReview(mergeReview); return; }
  const playback = e.target.closest('[data-wf-play]');
  if (playback) {
    e.preventDefault();
    void submitWorkflowAction({action: playback.dataset.wfPlay},
      {id: Number(playback.dataset.flowId), current_entry_id: playback.dataset.flowEntry ? Number(playback.dataset.flowEntry) : null});
    return;
  }
  const followup = e.target.closest('[data-wf-followup]');
  if (followup) {
    e.preventDefault();
    void handleWorkflowFollowup(followup);
    return;
  }
  const ref = e.target.closest('[data-focus-question], [data-ref], .worker-trace [data-jump-msg]');
  if (ref) {
    e.preventDefault();
    const {focusQuestion, ref:seq, jumpMsg} = ref.dataset;
    jumpToMessage(focusQuestion || seq || jumpMsg, Boolean(focusQuestion));
    return;
  }
  const share = e.target.closest('[data-share-reply]');
  if (share) {
    const reply = state.chatData.events.find(ev => ev.id === Number(share.dataset.shareReply) && ev.event_type === 'liaison_reply');
    if (!reply) return;
    if (draftEl.value.trim() || getDraftAttachments().length) return toast('请先处理输入框中的草稿');
    chooseAudience(true);
    draftEl.value = `请按对接人 @${reply.actor} 的答复推进（#${reply.id}）\n${reply.text}`;
    if (draftEl.value.length > 12000) toast('答复较长，请精简到 12000 字以内再发给全群');
    saveDraft();
    updateComposerState();
    return;
  }
  const quoteBtn = e.target.closest('[data-quote-seq]');
  if (quoteBtn) {
    draftEl.value = (draftEl.value ? draftEl.value + ' ' : '') + `#${quoteBtn.dataset.quoteSeq} `;
    saveDraft();
    updateComposerState();
    draftEl.focus();
    return;
  }
  const replySeat = e.target.closest('[data-reply-seat]');
  if (replySeat) {
    setComposerSingleTarget(replySeat.dataset.replySeat);
    return;
  }
  if (e.target.closest('[data-err-hub]')) {
    setView('hub', 'accounts');
    return;
  }
  if (e.target.closest('[data-err-gkey]')) {
    openGeminiKeyModal();
    return;
  }
  const reviewButton = e.target.closest('[data-review-command]');
  if (reviewButton) {
    void submitReviewDecision(reviewButton);
    return;
  }
  const action = e.target.closest('[data-run-action]');
  if (action) void submitRunAction(action);
});

async function submitStageAdvance(action) {
  const cid = state.activeChatId;
  if (!cid || !action?.token || state.advancingToken) return;
  state.advancingToken = action.token;
  renderWorkspaceChrome();
  renderDecisionGate();
  try {
    await api.advanceStage(cid, action);
    toast(action.label);
    await refreshChat();
    void refreshProjectsList().catch(() => {});
  } catch (err) {
    await refreshChat();
    toast(err.message);
  } finally {
    state.advancingToken = null;
    renderWorkspaceChrome();
    renderDecisionGate();
  }
}

async function submitAlignment(action) {
  const cid = state.activeChatId;
  if (!cid || !action?.token || state.aligningToken) return;
  state.aligningToken = action.token;
  renderWorkspaceChrome();
  renderDecisionGate();
  try {
    await api.requestAlignment(cid, action);
    toast(`已请 @${action.seat} 对齐想法`);
    await refreshChat();
  } catch (err) {
    await refreshChat();
    toast(err.message);
  } finally {
    state.aligningToken = null;
    renderWorkspaceChrome();
    renderDecisionGate();
  }
}

async function submitQuestionAnswer(seat, seq, rawText, native = false) {
  const cid = state.activeChatId;
  const text = String(rawText || '').trim();
  if (!cid || !seat || !seq) return;
  if (!text) {
    toast('请填写回答内容');
    return;
  }
  if (state.answeringQuestions.has(seq)) return;
  state.answeringQuestions.add(seq);
  renderTimeline();
  try {
    await api.answerQuestion(cid, seat, seq, { text });
    state.questionDrafts.get(cid)?.delete(seq);
    if (state.activeChatId !== cid) return;
    toast(native ? `已提交 #${seq} 的选择` : `已回答 #${seq}，原任务继续`);
    await refreshChat();
  } catch (err) {
    if (state.activeChatId === cid) {
      await refreshChat();
      toast(err.message);
    }
  } finally {
    state.answeringQuestions.delete(seq);
    if (native && state.activeChatId === cid && state.privateSeat === seat) await refreshPrivateDrawer();
    if (state.activeChatId === cid) renderTimeline();
  }
}

async function openSkillsModal() {
  const cid = state.activeChatId;
  if (!cid) return;
  let catalog;
  try {
    catalog = await api.getSkills(cid);
    state.skillsCatalog = catalog;
  } catch (err) {
    toast('读取可用 Skill 失败：' + err.message);
    return;
  }
  const participants = state.chatData?.participants || [];
  const allSkills = catalog.skills || [];
  const stageLabels = catalog.stages || {};
  const stageKeys = Object.keys(stageLabels);
  const skillById = new Map(allSkills.map((s) => [s.skill_id, s]));
  const rules = (state.discussion?.skill_injections || state.chatData?.chat?.discussion?.skill_injections || []).map((r) => ({
    skill_id: r.skill_id,
    seats: [...(r.seats || [])],
    stages: [...(r.stages || [])],
  }));
  const pickedSkills = new Set();
  const pickedSeats = new Set();
  const pickedStages = new Set();
  let query = '';
  let saving = false;

  const sourceLabel = (skillId, source) => {
    if (source === 'library') return '共享库';
    const family = String(skillId || '').split('/')[0].split(':')[1] || '';
    const prefix = source === 'project' ? '项目' : '本机';
    return family ? `${prefix} · ${family}` : prefix;
  };
  const scopeText = (items, mapFn, emptyText) => (items.length ? items.map(mapFn).join('、') : emptyText);

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">本群 Skill 文件夹</h2>
        <p class="modal-sub">选择文件夹、席位和阶段。匹配的本地 Agent 可在当轮浏览目录、按需读取资料。</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <div class="modal-body skill-modal-body">
      <div id="sk-err" class="form-error" hidden></div>

      <div class="field-group">
        <div class="field-head">
          <span class="ins-label" id="sk-rules-title">已启用规则（${rules.length}）</span>
          <button type="button" class="link-btn" id="sk-clear-rules" ${rules.length ? '' : 'hidden'}>清空全部</button>
        </div>
        <div id="sk-rules-list" class="skill-rules-list"></div>
      </div>

      <div class="skill-picker-box">
        <div class="field-head">
          <span class="ins-label">选择 Skill 文件夹（可多选）</span>
          <span class="card-actor-role" id="sk-picked-count">已勾选 0 项</span>
        </div>
        <input id="sk-search" class="input" type="text" placeholder="搜索文件夹名、路径或来源…" />
        <div id="sk-catalog-list" class="skill-picker-list"></div>

        <div class="field-group">
          <span class="card-actor-role">作用席位（不选 = 全群统一注入）</span>
          <div id="sk-seat-chips" class="skill-chip-row"></div>
        </div>

        <div class="field-group">
          <span class="card-actor-role">生效阶段（不选 = 全部阶段生效；注意区分「讨论评议」「想法对齐」「代码审查」）</span>
          <div id="sk-stage-chips" class="skill-chip-row"></div>
        </div>

        <div class="gate-btn-row">
          <span class="card-actor-role" id="sk-scope-preview">将统一注入到全部席位 · 全部阶段</span>
          <button type="button" class="btn btn-secondary btn-sm" id="sk-add-picked" disabled>添加到规则列表</button>
        </div>
      </div>

      <details class="clean-fold" id="sk-import-fold">
        <summary>＋ 导入共享 Skill</summary>
        <div class="clean-fold-body">
          <div class="segmented" style="align-self:flex-start">
            <button type="button" class="seg-btn active" data-sk-imp-mode="archive">上传压缩包</button>
            <button type="button" class="seg-btn" data-sk-imp-mode="path">从路径导入</button>
            <button type="button" class="seg-btn" data-sk-imp-mode="content">粘贴 Markdown</button>
          </div>
          <div id="sk-imp-archive-box" class="field-group">
            <label for="sk-imp-archive">选择 .zip 或 .skill 压缩包，导入后自动解压为一个文件夹。</label>
            <input id="sk-imp-archive" class="input" type="file" accept=".zip,.skill" />
          </div>
          <div id="sk-imp-path-box" class="field-group" hidden>
            <div class="gate-btn-row">
              <input id="sk-imp-path" class="input mono" type="text" placeholder="Skill 文件夹或压缩包的绝对路径" />
              <button id="sk-browse-folder" type="button" class="btn btn-secondary btn-sm">选择文件夹…</button>
            </div>
          </div>
          <div id="sk-imp-content-box" class="field-group" hidden>
            <textarea id="sk-imp-content" class="textarea mono" rows="4" placeholder="粘贴 SKILL.md 正文内容…"></textarea>
          </div>
          <input id="sk-imp-slug" class="input mono" type="text" aria-label="共享库目录名" placeholder="共享库目录名（可选）" />
          <div style="display:flex;justify-content:flex-end">
            <button type="button" class="btn btn-secondary btn-xs" id="sk-imp-submit">导入到共享目录</button>
          </div>
        </div>
      </details>
    </div>
    <div class="modal-foot">
      <span class="card-actor-role">实际送达记录见消息头与运行详情</span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="button" class="btn btn-primary" id="sk-save">保存生效</button>
      </div>
    </div>
    `,
    (dialog) => {
      const errBox = dialog.querySelector('#sk-err');
      const saveBtn = dialog.querySelector('#sk-save');
      const addBtn = dialog.querySelector('#sk-add-picked');
      const seatLabel = (id) => {
        const p = participants.find((x) => x.id === id);
        return p ? `@${p.display_tag}` : `@${id}`;
      };

      const renderRules = () => {
        dialog.querySelector('#sk-rules-title').textContent = `已启用规则（${rules.length}）`;
        dialog.querySelector('#sk-clear-rules').hidden = !rules.length;
        const box = dialog.querySelector('#sk-rules-list');
        if (!rules.length) {
          box.innerHTML = `<div class="card-actor-role">当前未配置 Skill 注入规则。</div>`;
          return;
        }
        box.innerHTML = rules
          .map((r, idx) => {
            const info = skillById.get(r.skill_id);
            const title = info ? info.name : r.skill_id;
            const src = info ? sourceLabel(info.skill_id, info.source) : r.skill_id.split('/')[0];
            return `<div class="skill-rule-row">
              <div style="min-width:0">
                <div class="skill-rule-head">
                  <strong>${escapeHtml(title)}</strong>
                  <span class="pill">${escapeHtml(src)}</span>
                  <span class="mono skill-id-sub">${escapeHtml(r.skill_id)}</span>
                </div>
                <div class="skill-rule-scope">
                  <span>席位：${escapeHtml(scopeText(r.seats, seatLabel, '全部席位'))}</span>
                  <span>·</span>
                  <span>阶段：${escapeHtml(scopeText(r.stages, (k) => stageLabels[k] || k, '全部阶段'))}</span>
                </div>
              </div>
              <button type="button" class="link-btn" style="color:var(--err);flex-shrink:0" data-sk-del="${idx}">移除</button>
            </div>`;
          })
          .join('');
        box.querySelectorAll('[data-sk-del]').forEach((b) => {
          b.onclick = () => {
            rules.splice(Number(b.dataset.skDel), 1);
            renderRules();
          };
        });
      };

      const updateScopePreview = () => {
        const seatArr = [...pickedSeats];
        const stageArr = [...pickedStages];
        dialog.querySelector('#sk-picked-count').textContent = `已勾选 ${pickedSkills.size} 项`;
        dialog.querySelector('#sk-scope-preview').textContent = `目标：${scopeText(
          seatArr,
          seatLabel,
          '全部席位',
        )} · ${scopeText(stageArr, (k) => stageLabels[k] || k, '全部阶段')}`;
        addBtn.disabled = pickedSkills.size === 0;
        addBtn.textContent = pickedSkills.size ? `添加所选（${pickedSkills.size}）到列表` : '添加到规则列表';
      };

      const renderCatalog = () => {
        const q = query.trim().toLowerCase();
        const filtered = allSkills.filter(
          (s) =>
            !q ||
            s.name.toLowerCase().includes(q) ||
            s.skill_id.toLowerCase().includes(q) ||
            (s.path || '').toLowerCase().includes(q) ||
            sourceLabel(s.skill_id, s.source).toLowerCase().includes(q) ||
            (s.source || '').toLowerCase().includes(q),
        );
        const box = dialog.querySelector('#sk-catalog-list');
        if (!filtered.length) {
          box.innerHTML = `<div class="card-actor-role" style="padding:10px">${
            allSkills.length ? '没有匹配的 Skill。' : '暂无可选 Skill，可以在下方导入。'
          }</div>`;
          return;
        }
        box.innerHTML = filtered
          .map((s) => {
            const checked = pickedSkills.has(s.skill_id);
            return `<label class="skill-item${checked ? ' checked' : ''}">
              <input type="checkbox" data-sk-pick="${escapeHtml(s.skill_id)}" ${checked ? 'checked' : ''} />
              <div class="skill-item-body">
                <div class="skill-rule-head">
                  <strong>${escapeHtml(s.name)}</strong>
                  <span class="pill${s.source === 'project' ? ' proposal' : ''}">${escapeHtml(sourceLabel(s.skill_id, s.source))}</span>
                  <span class="mono skill-id-sub">${escapeHtml(s.skill_id)}</span>
                </div>
                <div class="skill-item-desc mono" dir="auto">${escapeHtml(s.path || '')}</div>
              </div>
            </label>`;
          })
          .join('');
        box.querySelectorAll('[data-sk-pick]').forEach((chk) => {
          chk.onchange = () => {
            const id = chk.dataset.skPick;
            if (chk.checked) pickedSkills.add(id);
            else pickedSkills.delete(id);
            chk.closest('.skill-item')?.classList.toggle('checked', chk.checked);
            updateScopePreview();
          };
        });
      };

      const renderChips = () => {
        const seatBox = dialog.querySelector('#sk-seat-chips');
        seatBox.innerHTML =
          `<button type="button" class="target-chip${!pickedSeats.size ? ' selected' : ''}" data-sk-seat-all>全部席位</button>` +
          participants
            .map(
              (p) =>
                `<button type="button" class="target-chip${pickedSeats.has(p.id) ? ' selected' : ''}" data-sk-seat="${escapeHtml(
                  p.id,
                )}">@${escapeHtml(p.display_tag)}</button>`,
            )
            .join('');
        seatBox.querySelector('[data-sk-seat-all]').onclick = () => {
          pickedSeats.clear();
          renderChips();
          updateScopePreview();
        };
        seatBox.querySelectorAll('[data-sk-seat]').forEach((b) => {
          b.onclick = () => {
            const id = b.dataset.skSeat;
            if (pickedSeats.has(id)) pickedSeats.delete(id);
            else pickedSeats.add(id);
            renderChips();
            updateScopePreview();
          };
        });

        const stageBox = dialog.querySelector('#sk-stage-chips');
        stageBox.innerHTML =
          `<button type="button" class="target-chip${!pickedStages.size ? ' selected' : ''}" data-sk-stage-all>全部阶段</button>` +
          stageKeys
            .map(
              (key) =>
                `<button type="button" class="target-chip${pickedStages.has(key) ? ' selected' : ''}" data-sk-stage="${escapeHtml(
                  key,
                )}">${escapeHtml(stageLabels[key])}</button>`,
            )
            .join('');
        stageBox.querySelector('[data-sk-stage-all]').onclick = () => {
          pickedStages.clear();
          renderChips();
          updateScopePreview();
        };
        stageBox.querySelectorAll('[data-sk-stage]').forEach((b) => {
          b.onclick = () => {
            const key = b.dataset.skStage;
            if (pickedStages.has(key)) pickedStages.delete(key);
            else pickedStages.add(key);
            renderChips();
            updateScopePreview();
          };
        });
      };

      const commitPickedToRules = () => {
        if (!pickedSkills.size) return;
        const seats = participants.map((p) => p.id).filter((id) => pickedSeats.has(id));
        const stages = stageKeys.filter((k) => pickedStages.has(k));
        for (const sid of pickedSkills) {
          const dup = rules.some(
            (r) =>
              r.skill_id === sid &&
              JSON.stringify(r.seats) === JSON.stringify(seats) &&
              JSON.stringify(r.stages) === JSON.stringify(stages),
          );
          if (!dup) rules.push({ skill_id: sid, seats: [...seats], stages: [...stages] });
        }
        pickedSkills.clear();
        renderRules();
        renderCatalog();
        updateScopePreview();
      };

      renderRules();
      renderCatalog();
      renderChips();
      updateScopePreview();

      dialog.querySelector('#sk-search').oninput = (e) => {
        query = e.target.value;
        renderCatalog();
      };
      dialog.querySelector('#sk-clear-rules').onclick = () => {
        rules.length = 0;
        renderRules();
      };
      addBtn.onclick = commitPickedToRules;

      let impMode = 'archive';
      dialog.querySelector('#sk-browse-folder').onclick = async (ev) => {
        const button = ev.currentTarget;
        const input = dialog.querySelector('#sk-imp-path');
        button.disabled = true;
        try {
          const { path } = await api.pickFolder('skill', input.value.trim());
          if (path) input.value = path;
        } catch (err) {
          toast(err.message);
        } finally {
          button.disabled = false;
        }
      };
      dialog.querySelectorAll('[data-sk-imp-mode]').forEach((b) => {
        b.onclick = () => {
          impMode = b.dataset.skImpMode;
          dialog.querySelectorAll('[data-sk-imp-mode]').forEach((x) => x.classList.toggle('active', x === b));
          for (const mode of ['archive', 'path', 'content']) {
            dialog.querySelector(`#sk-imp-${mode}-box`).hidden = impMode !== mode;
          }
        };
      });
      dialog.querySelector('#sk-imp-submit')?.addEventListener('click', async (ev) => {
        const btn = ev.currentTarget;
        errBox.hidden = true;
        const mode = impMode;
        const input = dialog.querySelector(`#sk-imp-${mode}`);
        const slugInput = dialog.querySelector('#sk-imp-slug');
        const slug = slugInput.value.trim();
        if (mode === 'archive' ? !input.files.length : !input.value.trim()) {
          toast({ archive: '请选择 .zip 或 .skill 压缩包', path: '请填写本机路径', content: '请填写 Markdown 正文' }[mode]);
          return;
        }
        btn.disabled = true;
        btn.textContent = '导入中…';
        try {
          if (mode === 'archive') {
            await api.importSkillArchive(input.files[0], slug);
          } else {
            const payload = { [mode]: mode === 'path' ? input.value.trim() : input.value };
            if (slug) payload.slug = slug;
            await api.importSkill(payload);
          }
          const refreshed = await api.getSkills(cid);
          state.skillsCatalog = refreshed;
          allSkills.splice(0, allSkills.length, ...(refreshed.skills || []));
          skillById.clear();
          for (const s of allSkills) skillById.set(s.skill_id, s);
          input.value = '';
          slugInput.value = '';
          renderCatalog();
          renderRules();
          toast('已导入共享 Skill');
        } catch (err) {
          errBox.textContent = '导入 Skill 失败：' + err.message;
          errBox.hidden = false;
        } finally {
          btn.disabled = false;
          btn.textContent = '导入到共享目录';
        }
      });
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      saveBtn.onclick = async () => {
        if (saving) return;
        if (pickedSkills.size) commitPickedToRules();
        saving = true;
        saveBtn.disabled = true;
        errBox.hidden = true;
        try {
          await api.patchDiscussion(cid, { skill_injections: rules });
          await refreshChat();
          renderInspector(true);
          closeModal();
          toast(rules.length ? `已保存 ${rules.length} 条 Skill 注入规则` : '已清空本群 Skill 注入规则');
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          saveBtn.disabled = false;
        } finally {
          saving = false;
        }
      };
    },
  );
}

async function submitRunAction(button) {
  const { seat, runAction, runId, to } = button.dataset;
  button.disabled = true;
  try {
    await api.participantAction(state.activeChatId, seat, runAction, { run_id: Number(runId), ...(to && { to }) });
    await refreshChat();
    toast(to ? `已交给 @${to} 继续` : { retry: '已重试该轮', skip: '已跳过该轮讨论发言', stop: '已请求停止该轮' }[runAction]);
  } catch (err) {
    await refreshChat();
    toast(err.message);
  } finally {
    button.disabled = false;
  }
}

// ==================== MESSAGING SUBMISSION & GLOBAL PAUSE ====================
async function requestPauseAll() {
  const cid = state.activeChatId;
  if (!cid || state.pauseState === 'stopping') return;
  state.pauseState = 'stopping';
  renderWorkspaceChrome();
  renderCodeWorkspace();
  try {
    const res = await api.pauseChat(cid);
    if (res?.pause_state) state.pauseState = res.pause_state;
    await refreshChat();
  } catch (err) {
    toast('暂停请求失败：' + err.message);
    await refreshChat();
  }
}

async function submitReviewDecision(button) {
  const runId = Number(button.dataset.reviewRun);
  const decision = state.chatData?.chat?.review_decision;
  if (decision?.run_id !== runId || button.disabled) return;
  const buttons = document.querySelectorAll(`[data-review-run="${runId}"]`);
  buttons.forEach((b) => { b.disabled = true; });
  try {
    await sendControlCommand(button.dataset.reviewCommand, runId);
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}

async function sendControlCommand(text, reviewRunId) {
  const cid = state.activeChatId;
  if (!cid) return;
  try {
    const payload = { text, client_request_id: crypto.randomUUID() };
    if (reviewRunId) payload.review_run_id = reviewRunId;
    await api.postMessage(cid, payload);
    if (cid === state.activeChatId) await refreshChat();
    await refreshProjectsList();
  } catch (err) {
    if (cid !== state.activeChatId) return;
    if (reviewRunId && err.status === 409) await refreshChat();
    state.sendNotice = err.message;
    updateNotices();
    toast(err.message);
  }
}

function renderWorkflowControls() {
  if (state.workspaceMode === 'chat') renderWorkspaceChrome();
  else if (state.workspaceMode === 'code') renderCodeWorkspace();
  else renderWorkflowWorkspace();
}

draftEl.oninput = () => {
  saveDraft();
  updateComposerState();
};
draftEl.onkeydown = (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    if (!$('btn-send').disabled) $('composer').requestSubmit();
  }
};

$('composer').onsubmit = async (e) => {
  e.preventDefault();
  const original = draftEl.value;
  const text = original.trim();
  let cid = state.activeChatId;
  const pid = state.activeProjectId;
  const selectionAtSend = selectionSerial;
  const initialKey = draftKey(cid);
  const draftAtts = [...getDraftAttachments(initialKey)];
  if (!text && !draftAtts.length) return;
  if (state.pendingSend.has(initialKey) || uploading.has(initialKey) ||
      (cid && (!state.chatData || changingContact === cid)) || missingRecipient()) return;
  const submitted = currentDraft();

  const wasCompleted = codeWorkflowOverview()?.status === 'completed';
  state.pendingSend.add(initialKey);
  if (wasCompleted) renderWorkflowControls();
  updateComposerState();

  try {
    const payload = { text };
    const attIds = [...new Set(draftAtts.map((x) => x.id))].slice(0, 16);
    if (attIds.length) payload.attachment_ids = attIds;
    const overrides = {};
    const om = $('once-model').value.trim();
    const oe = $('once-effort').value.trim();
    const ot = $('once-temp').value.trim();
    if (om) overrides.model = om;
    if (oe) overrides.effort = oe;
    if (ot) overrides.temperature = parseFloat(ot);
    if (Object.keys(overrides).length) payload.overrides = overrides;

    if (state.composerTargets.length) {
      payload.targets = [...state.composerTargets];
      payload.visibility = state.composerTargets.length === 1 ? state.composerVisibility : 'directed';
      if (state.composerTargets.length === 1 && payload.visibility === 'directed' && state.composerTask !== 'direct') {
        payload.task = state.composerTask;
      }
    } else if (recipientMode(state, text) === 'contact') {
      payload.task = 'liaison';
      if (submitted.contact) payload.targets = [submitted.contact];
    } else if (state.composerMode !== 'soft') {
      payload.mode = state.composerMode;
    } else if (cid && recipientMode(state, text) === 'all') {
      let destination = groupDestination();
      let resume = resumeOnSend();
      if (!destination && !resume && (state.pauseState === 'stopping' || state.stageActions?.workflow_status === 'stopping')) {
        // The pause acknowledgement can arrive before the previous writer releases its workspace.
        const until = Date.now() + 30000;
        while (Date.now() < until && state.activeChatId === cid) {
          await new Promise(resolve => setTimeout(resolve, 250));
          const stage = await api.getStageActions(cid);
          if (selectionAtSend !== selectionSerial || state.activeChatId !== cid) return;
          destination = stage.continuations?.[0];
          resume = stage.resume_task_id;
          if (destination || resume) break;
        }
        if (!destination && !resume) throw new Error('尚未找到可继续的步骤，消息已保留');
      }
      if (resume) payload.resume_task_id = resume;
      else if (destination) payload.continuation = destination.token;
    }

    if (!cid) {
      if (!pid) {
        openProjectModal(null);
        return;
      }
      const created = await api.createChat(pid, '新题目');
      cid = created.id;
      state.pendingSend.add(draftKey(cid));
      storeDraft(cid, submitted);
      clearSubmittedDraft(initialKey, submitted);
      if (selectionSerial === selectionAtSend && draftEl.value === original) draftEl.value = '';
      await refreshProjectsList();
      if (selectionSerial === selectionAtSend && !pendingProjectId && !draftEl.value) await selectProject(pid, cid);
      if (payload.task === 'liaison' && cid === state.activeChatId && state.chatData?.chat.liaison) {
        payload.targets = [state.chatData.chat.liaison];
      }
      updateComposerState();
    }
    const key = draftKey(cid);
    const fingerprint = JSON.stringify(payload);
    let retry = state.retries.get(key);
    if (!retry) {
      try {
        retry = JSON.parse(storage('workbench.retry.' + key));
      } catch {
        retry = null;
      }
    }
    const clientId = retry?.fingerprint === fingerprint ? retry.clientId : crypto.randomUUID();
    state.retries.set(key, { fingerprint, clientId });
    storage('workbench.retry.' + key, JSON.stringify({ fingerprint, clientId }));
    const sent = await api.postMessage(cid, { ...payload, client_request_id: clientId });

    state.retries.delete(key);
    storage('workbench.retry.' + key, '');
    const unchanged = clearSubmittedDraft(key, submitted);
    if (state.activeChatId === cid) {
      if (unchanged && draftEl.value === original) {
        draftEl.value = '';
        if (state.composerMode === 'interrupt') state.composerMode = 'soft';
        if (!submitted.targets.length && state.composerMode === 'soft') {
          state.composerContact = submitted.contact === false && submitted.mode === 'soft' ? false : null;
        }
        onceFields.forEach(id => { $(id).value = ''; });
        renderComposerControls();
      }
    }
    if (!unchanged && draftAtts.length) setDraftAttachments(key, getDraftAttachments(key).filter(x => !attIds.includes(x.id)));
    if (state.activeChatId === cid) {
      renderComposerAttachments();
      state.sendNotice = '';
      updateNotices();
      if (sent?.resumed) {
        toast(sent.status_text || '已发送本条，继续当前步骤');
      } else if (sent?.selection_run_id) {
        toast(`已交给 @${sent.liaison} 选择接续步骤`);
      } else if (sent?.workflow_run_id && sent.node_name) {
        toast(`已接续「${sent.node_name}」`);
      } else if (sent?.status_text) {
        toast(sent.status_text);
      }
      // If user sent a private whisper from main composer, open that seat's private drawer so they immediately see the reply!
      if (unchanged && payload.visibility === 'private' && payload.targets?.length === 1 && !state.privateSeat) {
        void openPrivateDrawer(payload.targets[0]);
      }
      await Promise.all([refreshChat(), sent?.workflow_run_id && refreshWorkflowRun(cid, sent.workflow_run_id)]);
    }
    void refreshProjectsList().catch(() => {});
  } catch (err) {
    if (state.activeChatId === cid) {
      state.sendNotice = '发送未确认：' + err.message;
      updateNotices();
      if (err.status === 409) await refreshChat();
    }
  } finally {
    state.pendingSend.delete(initialKey);
    state.pendingSend.delete(draftKey(cid));
    if (wasCompleted && state.activeChatId === cid) renderWorkflowControls();
    updateComposerState();
  }
};

// ==================== PROJECT & NEW CHAT MODALS ====================
async function openProjectFolder(event) {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const current = state.projectDetails.get(state.activeProjectId);
    const { path } = await api.pickFolder('project', current?.path);
    if (!path) return;
    setDrawers({});
    await enterOpenedProject(await api.openProject({ path }), true);
  } catch (err) {
    toast(err.message);
  } finally {
    button.disabled = false;
  }
}

async function enterOpenedProject(project, autoChat) {
  state.projectDetails.set(project.id, project);
  state.expandedProjects.add(project.id);
  const chat = project.created !== false && autoChat ? await api.createChat(project.id, '新题目') : null;
  await refreshProjectsList();
  await selectProject(project.id, chat?.id, project);
  toast(`已打开项目「${project.name}」`);
}

function openProjectModal(existing) {
  const isEdit = Boolean(existing?.id);
  const mcpRows = Object.entries(existing?.mcp_servers || {}).map(([name, cfg]) => ({
    name,
    type: cfg.url ? 'url' : 'command',
    value: cfg.url || [cfg.command, ...(cfg.args || [])].join(' '),
  }));

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${isEdit ? '编辑项目设置' : '新建 / 打开项目'}</h2>
        <p class="modal-sub">${
          isEdit
            ? '修改名称、编码公约或 MCP 清单'
            : '创建共享工作目录并同步 AGENTS.md / CLAUDE.md / .gemini/settings.json'
        }</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="proj-form" class="modal-body">
      <div id="proj-err" class="form-error" hidden></div>
      <div class="field-group">
        <label class="ins-label" for="pm-name">项目名称</label>
        <input id="pm-name" class="input" type="text" maxlength="60" placeholder="例如：订单台（留空自动命名）" value="${escapeHtml(
          existing?.name || '',
        )}" />
      </div>
      ${
        isEdit
          ? `<div class="field-group"><span class="ins-label">工作目录</span><div class="path-box">${escapeHtml(
              existing.path || '',
            )}</div></div>`
          : `<div class="field-group">
              <span class="ins-label">目录来源</span>
              <div class="segmented" style="width:100%;display:grid;grid-template-columns:repeat(3,1fr)">
                <button type="button" class="seg-btn active" data-loc="auto">新建文件夹</button>
                <button type="button" class="seg-btn" data-loc="path">打开已有文件夹</button>
                <button type="button" class="seg-btn" data-loc="git">Git Clone</button>
              </div>
              <input id="pm-repo" class="input mono" aria-label="Git 仓库地址" placeholder="Git 仓库地址或本地仓库路径" hidden />
              <label class="ins-label" id="pm-path-label" for="pm-loc">父文件夹</label>
              <div class="field-head">
                <input id="pm-loc" class="input mono" type="text" placeholder="留空使用工作台默认位置" />
                <button id="pm-browse" type="button" class="btn btn-secondary">选择文件夹…</button>
              </div>
            </div>`
      }
      ${rulesField(existing)}
      <div class="field-group">
        <div class="field-head">
          <span class="ins-label">项目 MCP 服务器</span>
          <button type="button" class="link-btn" id="pm-add-mcp">＋ 添加一项</button>
        </div>
        <div id="pm-mcp-list" style="display:flex;flex-direction:column;gap:6px"></div>
      </div>
    </form>
    <div class="modal-foot">
      ${
        isEdit
          ? `<span class="card-actor-role">重命名沿用原目录</span>`
          : `<label style="display:flex;align-items:center;gap:6px;font-size:12px;cursor:pointer"><input id="pm-auto-chat" type="checkbox" checked />创建后自动新建并进入群聊</label>`
      }
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="proj-form" class="btn btn-primary" id="pm-submit">${
          isEdit ? '保存并同步' : '创建并同步'
        }</button>
      </div>
    </div>
    `,
    (dialog) => {
      let locMode = 'auto';
      const pathInput = dialog.querySelector('#pm-loc');
      const browse = dialog.querySelector('#pm-browse');
      const submit = dialog.querySelector('#pm-submit');
      const errBox = dialog.querySelector('#proj-err');
      const ruleChanges = bindRulesField(dialog, existing);
      const purpose = () => locMode === 'path' ? 'project' : 'parent';
      const paths = { project: '', parent: '' };
      async function pickFolder() {
        if (browse.disabled || submit.disabled) return;
        browse.disabled = submit.disabled = true;
        const kind = purpose();
        try {
          const { path } = await api.pickFolder(kind, pathInput.value.trim());
          if (kind !== purpose() || !pathInput.isConnected) return;
          if (path) pathInput.value = path;
          errBox.hidden = true;
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
        } finally {
          browse.disabled = submit.disabled = false;
        }
      }
      if (browse) browse.onclick = pickFolder;
      const rows = [...mcpRows];
      const originalRows = JSON.stringify(rows);
      const renderMcp = () => {
        const list = dialog.querySelector('#pm-mcp-list');
        if (!rows.length) {
          list.innerHTML = `<div class="card-actor-role">暂无 MCP 配置。</div>`;
          return;
        }
        list.innerHTML = rows
          .map(
            (r, i) => `<div class="mcp-row">
              <input type="text" class="input mono" data-mn="${i}" placeholder="名称" value="${escapeHtml(r.name)}" />
              <select class="select" data-mt="${i}">
                <option value="url" ${r.type === 'url' ? 'selected' : ''}>HTTP</option>
                <option value="command" ${r.type === 'command' ? 'selected' : ''}>命令</option>
              </select>
              <input type="text" class="input mono" data-mv="${i}" placeholder="${
                r.type === 'url' ? 'https://example.org/mcp' : 'npx -y @pkg/mcp'
              }" value="${escapeHtml(r.value)}" />
              <button type="button" class="icon-btn" data-md="${i}">✕</button>
            </div>`,
          )
          .join('');
        list.querySelectorAll('[data-mn]').forEach((el) => (el.oninput = () => (rows[Number(el.dataset.mn)].name = el.value)));
        list.querySelectorAll('[data-mt]').forEach((el) => (el.onchange = () => { rows[Number(el.dataset.mt)].type = el.value; renderMcp(); }));
        list.querySelectorAll('[data-mv]').forEach((el) => (el.oninput = () => (rows[Number(el.dataset.mv)].value = el.value)));
        list.querySelectorAll('[data-md]').forEach((el) => (el.onclick = () => { rows.splice(Number(el.dataset.md), 1); renderMcp(); }));
      };
      renderMcp();
      dialog.querySelector('#pm-add-mcp').onclick = () => {
        rows.push({ name: '', type: 'url', value: '' });
        renderMcp();
      };
      dialog.querySelectorAll('[data-loc]').forEach((btn) => {
        btn.onclick = () => {
          if (locMode === btn.dataset.loc) return;
          paths[purpose()] = pathInput.value;
          locMode = btn.dataset.loc;
          dialog.querySelectorAll('[data-loc]').forEach((b) => b.classList.toggle('active', b === btn));
          pathInput.value = paths[purpose()];
          pathInput.required = locMode === 'path';
          pathInput.placeholder = locMode === 'path' ? '浏览或输入项目的绝对路径' : '留空使用工作台默认位置';
          dialog.querySelector('#pm-path-label').textContent = locMode === 'path' ? '项目文件夹' : '父文件夹';
          dialog.querySelector('#pm-repo').hidden = locMode !== 'git';
          dialog.querySelector('#pm-repo').required = locMode === 'git';
          dialog.querySelector('#pm-submit').textContent = locMode === 'path' ? '打开并同步' : '创建并同步';
          if (locMode === 'path') void pickFolder();
        };
      });
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      dialog.querySelector('#proj-form').onsubmit = async (e) => {
        e.preventDefault();
        const btn = dialog.querySelector('#pm-submit');
        errBox.hidden = true;
        const mcpObj = {};
        for (const r of rows) {
          const n = r.name.trim();
          const v = r.value.trim();
          if (!n && !v) continue;
          if (!n || !v) {
            errBox.textContent = 'MCP 需填名称与地址/命令';
            errBox.hidden = false;
            return;
          }
          if (r.type === 'url') mcpObj[n] = { url: v };
          else {
            const parts = v.split(/\s+/).filter(Boolean);
            mcpObj[n] = { command: parts[0], args: parts.slice(1) };
          }
        }
        const name = dialog.querySelector('#pm-name').value.trim();
        const instructions = dialog.querySelector('#pm-instructions').value;
        btn.disabled = true;
        try {
          if (isEdit) {
            const payload = {};
            if (name && name !== existing.name) payload.name = name;
            Object.assign(payload, ruleChanges());
            if (JSON.stringify(rows) !== originalRows) payload.mcp_servers = mcpObj;
            if (Object.keys(payload).length) {
              const updated = await api.updateProject(existing.id, payload);
              state.projectDetails.set(existing.id, updated);
              await refreshProjectsList();
              renderWorkspaceChrome();
              renderInspector(true);
            }
            closeModal();
            toast('项目设置已更新');
          } else {
            const payload = {};
            if (name) payload.name = name;
            const folder = pathInput.value.trim();
            if (locMode === 'path') payload.path = folder;
            else if (folder) payload.parent_path = folder;
            if (locMode === 'git') payload.git_url = dialog.querySelector('#pm-repo').value.trim();
            if (instructions.trim()) payload.instructions = instructions;
            if (Object.keys(mcpObj).length) payload.mcp_servers = mcpObj;
            const autoChat = dialog.querySelector('#pm-auto-chat').checked;
            const project = locMode === 'path' ? await api.openProject(payload) : await api.createProject(payload);
            await enterOpenedProject(project, autoChat);
            if (pathInput.isConnected) closeModal();
          }
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

async function openNewChatModal(pid, title = '') {
  let defaults;
  let legacy = false;
  try {
    defaults = await api.getChatDefaults();
  } catch (err) {
    if (err.status !== 404) {
      toast(err.message);
      return;
    }
    legacy = true;
    defaults = { participants: [{ agent_id: 'gemini', display_tag: 'Gemini' }, { agent_id: 'gpt', display_tag: 'GPT' }] };
  }
  const proj = state.projects.find((p) => p.id === pid);
  const defaultIds = new Set(defaults.participants.map((p) => p.agent_id));
  const seatNames = defaults.participants.map((p) => p.display_tag || p.agent_id).join('、');
  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">在「${escapeHtml(proj?.name || '项目')}」下新建群聊</h2>
        <p class="modal-sub">默认成员 · ${escapeHtml(seatNames)}</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="chat-form" class="modal-body">
      <div id="chat-err" class="form-error" hidden></div>
      <div class="field-group">
        <label class="ins-label" for="cm-title">群聊标题（可选）</label>
        <input id="cm-title" class="input" type="text" maxlength="80" value="${escapeHtml(title)}" placeholder="留空默认「新题目」，首条需求自动命名" />
      </div>
      ${legacy ? '<p class="modal-sub">重启工作台后可使用已保存的新群默认配置。</p>' : ''}
      <details class="clean-fold">
        <summary>调整本次配置</summary>
        <div class="clean-fold-body">
          <div class="field-group"><span class="ins-label">群聊成员</span><div class="seat-action-bar">
            ${state.agents.map((a) => `<label><input type="checkbox" name="cm-agent" value="${escapeHtml(a.id)}" ${defaultIds.has(a.id) ? 'checked' : ''}> ${escapeHtml(agentLabel(a))}</label>`).join('')}
            ${(defaults.missing_agent_ids || []).map((id) => `<label><input type="checkbox" name="cm-agent" value="${escapeHtml(id)}" checked> ${escapeHtml(id)}（已移除）</label>`).join('')}
          </div></div>
          <label class="field-group"><span class="ins-label">讨论方式</span>
            <select id="cm-mode" class="select">
              <option value="">使用默认配置</option>
              <option value="parallel">并行讨论 · 人工拍板</option>
              <option value="sequential">顺序接力 · 自动推进</option>
            </select>
          </label>
          ${defaults.custom ? '<button type="button" class="link-btn" id="cm-reset">恢复所有项目的新群默认（GPT、Gemini）</button>' : ''}
        </div>
      </details>
    </form>
    <div class="modal-foot">
      <span></span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="chat-form" class="btn btn-primary" id="cm-submit">创建群聊</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const reset = dialog.querySelector('#cm-reset');
      if (reset) reset.onclick = async () => {
        reset.disabled = true;
        const title = dialog.querySelector('#cm-title').value;
        try {
          await api.resetChatDefaults();
          if (reset.isConnected) await openNewChatModal(pid, title);
        } catch (err) {
          toast(err.message);
        } finally {
          reset.disabled = false;
        }
      };
      dialog.querySelector('#chat-form').onsubmit = async (e) => {
        e.preventDefault();
        const btn = dialog.querySelector('#cm-submit');
        btn.disabled = true;
        try {
          const title = dialog.querySelector('#cm-title').value.trim();
          const members = [...dialog.querySelectorAll('[name="cm-agent"]')];
          const options = {};
          if (legacy || members.some((el) => el.checked !== el.defaultChecked)) {
            const ids = members.filter((el) => el.checked).map((el) => el.value);
            if (!ids.length) throw new Error('请选择至少一个群聊成员');
            options.agent_ids = ids;
          }
          const mode = dialog.querySelector('#cm-mode').value;
          if (mode) options.discussion = { mode, manual_approval: mode === 'parallel' };
          const created = await api.createChat(pid, title || undefined, options);
          await refreshProjectsList();
          closeModal();
          await selectProject(pid, created.id);
          draftEl.focus();
        } catch (err) {
          const box = dialog.querySelector('#chat-err');
          box.textContent = err.message;
          box.hidden = false;
          btn.disabled = false;
        }
      };
    },
  );
}

// ==================== DATA REFRESH & BOOTSTRAP ====================
async function refreshProjectDetail(pid) {
  if (!pid) return;
  const original = state.projectDetails.get(pid);
  try {
    const detail = await api.getProject(pid);
    if (state.projectDetails.get(pid) !== original) return;
    state.projectDetails.set(pid, detail);
    renderSidebarTree();
    if (pid === state.activeProjectId) {
      renderRulesButton();
      renderInspector();
      renderEmptyState();
    }
  } catch {
    /* Non-fatal. */
  }
}

let sidebarSerial = 0;
async function refreshProjectsList() {
  const serial = ++sidebarSerial;
  const {projects, folders, chats} = await api.sidebar();
  if (serial !== sidebarSerial) return;
  const selected = () => state.projectChats.get(state.activeProjectId)?.find(c => c.id === state.activeChatId);
  const previous = selected();
  checkCompletions(chats);
  state.projects = projects;
  state.projectChats = new Map(projects.map(p => [p.id, []]));
  for (const chat of chats) state.projectChats.get(chat.project_id)?.push(chat);
  rootFolders = [];
  chatFolders.clear();
  for (const f of folders) {
    if (!f.project_id) rootFolders.push(f);
    else {
      if (!chatFolders.has(f.project_id)) chatFolders.set(f.project_id, []);
      chatFolders.get(f.project_id).push(f);
    }
  }
  renderSidebarTree();
  const current = selected();
  if (state.chatData && (current?.attention_key !== previous?.attention_key ||
      current?.ignored_attention !== previous?.ignored_attention)) renderWorkspaceChrome();
}

// Coalesce concurrent requests. A refresh requested after a write must still see that write.
let currentRead;
function refreshChat() {
  const cid = state.activeChatId;
  if (!cid) return Promise.resolve();
  const serial = state.readSerial;
  if (currentRead?.serial === serial) {
    return currentRead.next ??= currentRead.promise.then(() => {
      if (serial === state.readSerial) return refreshChat();
    });
  }
  const job = {serial};
  currentRead = job;
  job.promise = readChat(cid, serial).finally(() => {
    if (currentRead === job) currentRead = null;
  });
  return job.promise;
}

async function readChat(cid, serial) {
  const after = state.chatData?.cursor || 0;
  try {
    const include = after ? undefined : timelineNav.restoreSeq();
    const chatData = await api.chatView(cid, after, {limit:include ? historyLimit : firstPageLimit, include});
    if (state.activeChatId !== cid || state.readSerial !== serial) return;
    const {discussion:disc, stage_actions:stageActions, execution_trace:trace} = chatData;
    const previous = state.chatData;
    // A send response can refresh the chat before its SSE receipt arrives. Only
    // animate newly observed receipts, never older messages or a full reload.
    const seen = Math.max(after, previous?.events?.at(-1)?.id || 0);
    const receipts = chatData.after ? chatData.events.filter(e => e.id > seen &&
      ['liaison_accepted', 'mention_accepted', 'supplement_delivered', 'agent_request', 'agent_reply'].includes(e.event_type)) : [];
    if (chatData.after) chatData.history_before = previous?.history_before;
    olderMessages.hidden = !chatData.history_before;
    chatData.events = mergeChatEvents(previous?.events || [], chatData, after);
    if (after && !chatData.after) {
      state.streamBuffers.clear();
      clearRunActivity();
      connectChatStream(null);
    }
    state.chatData = chatData;
    state.stageActions = stageActions;
    state.executionTrace = trace;
    state.pauseState = chatData.chat?.pause_state || trace?.pause_state || 'idle';
    const chat = chatData.chat;
    state.discussion = disc;
    if (!state.chatStream) connectChatStream(cid, chatData.cursor);
    else state.chatStream.updateCursor(chatData.cursor);
    if (previous && (previous.chat.phase !== chat.phase || previous.chat.title !== chat.title ||
        previous.stage_actions.workflow_status !== stageActions.workflow_status ||
        previous.stage_actions.wait_reason?.code !== stageActions.wait_reason?.code ||
        previous.stage_actions.wait_reason?.task_id !== stageActions.wait_reason?.task_id ||
        previous.runs.at(-1)?.status !== chatData.runs.at(-1)?.status ||
        chatData.events.some(e => e.id > after && e.event_type.startsWith('native_approval')))) {
      void refreshProjectsList().catch(() => {});
    }

    // Ensure models are cached for any newly added custom agent sitting in a seat
    const missingAids = (chatData.participants || [])
      .map((p) => p.project_agent_id || p.agent_id)
      .filter((aid) => aid && !state.modelsByAgent.has(aid));
    if (missingAids.length) void loadAgentModels(missingAids).then(() => {
      if (state.readSerial !== serial) return;
      renderInspector(true);
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: true });
    });

    if (state.sseStatus === 'live') showConnection('');
    updateNotices();
    renderWorkspaceChrome();
    renderTimeline();
    renderCodeWorkspace();
    renderInspector();
    if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: true });
    receipts.forEach(activityEvent);
    if (
      (chat.phase === 'workflow' || stageActions?.phase === 'workflow') &&
      (!getActiveWorkflowRun() || state.sseStatus !== 'live')
    ) {
      onWorkflowSseEvent();
    }
  } catch (err) {
    if (state.activeChatId === cid && state.readSerial === serial) {
      showConnection(err.status === 404 ? '找不到当前群聊，请从侧栏重新选择。' : err.message + '。正在重试…');
    }
  }
}

let opening = false;
let initialized = false;
function showConnection(message) {
  $('connection-text').textContent = message;
  $('connection-bar').hidden = !message;
}

async function reconnect() {
  const button = $('retry-connection');
  if (button.disabled) return;
  button.disabled = true;
  try {
    if (!initialized) return await loadWorkspace();
    if (state.activeChatId) {
      connectChatStream(null);
      await refreshChat();
    }
    await refreshProjectsList();
    if (!state.activeChatId) showConnection('');
  } catch (err) {
    showConnection(err.message + '。正在重试…');
  } finally {
    button.disabled = false;
  }
}

async function bootstrap() {
  void checkWorkbenchOnStartup();
  syncThemeIcon();
  initActivityMotion();
  if (storage('workbench.sidebar-collapsed') === '1' && window.innerWidth > 840) {
    document.body.classList.add('sidebar-collapsed');
  }

  initHub({
    onCatalogChanged: () => {
      renderInspector(true);
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: true });
      if (state.activeProjectId) void refreshProjectDetail(state.activeProjectId);
      if (state.activeChatId) {
        void refreshChat();
        void refreshActiveSeatModels({ force: true });
      }
    },
    onRenderAll: () => {
      renderInspector();
      renderTimeline();
      if (state.workspaceMode === 'workflow') renderWorkflowWorkspace({ fromPoll: true });
    },
  });

  initInspector({
    onEditWorkflow: id => {
      setDrawers({});
      selectWorkflowDraft(id);
      setWorkspaceMode('workflow');
    },
    onPrivateSeatChanged: renderNativeNotice,
    onRunAction: submitRunAction,
    onTargetSeat: (seatId) => setComposerSingleTarget(seatId),
    onRefreshChat: () => refreshChat(),
    onRefreshSources: async () => {
      await Promise.all([refreshSourcesData(), loadAgentModels()]);
      renderRunnerDots();
      if (state.view === 'hub') renderHub();
    },
    onEditProject: () => editCurrentProject(),
    onEditAgent: openRegisteredAgent,
    onOpenHub: (tab) => setView('hub', tab),
    onOpenSkills: () => void openSkillsModal(),
    onLoadModels: (aids) => loadAgentModels(aids),
  });

  initFilePreview({
    onSnapshotAttached: (entry) => addDraftAttachment(entry),
  });

  initWorkflowCanvas({
    onOverviewChanged: () => {
      if (state.inspectorTab === 'flow') renderInspector();
      if (state.workspaceMode === 'chat') renderWorkspaceChrome();
      renderCodeWorkspace();
    },
    onRefreshChat: () => refreshChat(),
    onJumpToMessage: jumpToMessage,
    onOpenAddSeat: (agent, onJoined) => openSeatModal(null, agent, onJoined),
    onOpenEditAgent: (agent) => openAgentModal(agent),
    onOpenFilePreview: (opts) => void openFilePreview(opts),
  });

  initCodeView({
    onRefreshChat: () => refreshChat(),
    onRunAction: submitRunAction,
    onSendControl: (cmd) => sendControlCommand(cmd),
    onReviewDecision: submitReviewDecision,
    onPauseAll: () => requestPauseAll(),
    onInspectRun: (runId) => openRunDetailModal(runId),
    onOpenPrivate: (seatId) => openPrivateDrawer(seatId),
    onJumpToMessage: jumpToMessage,
    onLeaveChat: timelineNav.remember,
    onModeChanged: (mode) => {
      clearMotion();
      if (mode !== 'chat') timelineNav.close();
      renderWorkspaceChrome();
      if (mode === 'chat') refreshReadingPosition();
      if (mode === 'workflow') {
        renderWorkflowWorkspace();
        if (state.activeChatId) void loadWorkflowForChat(state.activeChatId, { keepDraft: true });
      }
    },
  });

  $('retry-connection').onclick = reconnect;
  await loadWorkspace();
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      if (!initialized) void loadWorkspace();
      else if (state.activeChatId && state.view === 'chat') void refreshChat().then(checkVisibleLogin);
      pollPendingLogins();
    }
  });
  window.addEventListener('focus', () => void checkVisibleLogin());
  window.addEventListener('online', reconnect);

  let tick = 0;
  for (;;) {
    await new Promise((r) => setTimeout(r, 3500));
    if (document.hidden) continue;
    if (!initialized) {
      await loadWorkspace();
      continue;
    }
    tick++;
    loadInitialCatalog();
    pollPendingLogins();
    const busy = getActiveRuns(state.chatData?.runs).length > 0;
    if (state.activeChatId && state.view === 'chat' &&
        (state.sseStatus !== 'live' || !$('connection-bar').hidden || tick % (busy ? 2 : 6) === 0)) {
      await refreshChat();
    }
    if (tick % 2 === 0) {
      void checkVisibleLogin(30000);
      await refreshProjectsList().catch(() => {});
    }
  }
}

// A slow client or account check must not delay opening the last conversation.
let initialCatalog;
let pollingCatalog = false;
async function refreshPendingCatalog() {
  if (pollingCatalog) return;
  const pending = state.runners.filter(r => r.catalog_pending);
  if (!pending.length) return;
  pollingCatalog = true;
  try {
    // Reading the in-memory catalog does not launch a CLI or run another quota check.
    const result = await api.listAgents();
    const finished = pending.filter(r => result.runners.some(n => n.runner === r.runner && !n.catalog_pending));
    if (!finished.length) return;
    await refreshSourcesData(result);
    const ids = state.agents.filter(a => finished.some(r => r.runner === a.runner)).map(a => a.id);
    await loadAgentModels(ids);
    renderRunnerDots();
    const pid = state.activeProjectId;
    if (pid) {
      const original = state.projectDetails.get(pid);
      const updated = await api.getProject(pid);
      if (state.projectDetails.get(pid) === original) state.projectDetails.set(pid, updated);
    }
    if (state.view === 'hub') {
      if (['accounts', 'agents'].includes(state.hubTab)) renderHub();
    } else {
      if (state.expandedSeatId) void refreshActiveSeatModels();
      if (state.chatData && !state.chatData.events.length) void refreshChat();
      renderInspector();
    }
  } catch { /* A temporary disconnect is retried by the existing workspace poll. */ }
  finally { pollingCatalog = false; }
}
function loadInitialCatalog() {
  if (initialCatalog) return void refreshPendingCatalog();
  const dots = $('sidebar-runner-dots');
  dots.textContent = '加载中…';
  initialCatalog = refreshSourcesData().then(() => {
    renderRunnerDots();
    if (state.view === 'hub') {
      if (['agents', 'accounts'].includes(state.hubTab)) switchHubTab(state.hubTab);
      else if (state.hubTab === 'providers') renderHub();
    } else if (state.chatData || !state.activeProjectId) {
      renderEmptyState();
      renderInspector();
    }
  }, () => {
    dots.textContent = '待重连';
    initialCatalog = null;
  });
}

async function loadWorkspace() {
  if (opening) return;
  opening = true;
  const serial = selectionSerial;
  try {
    loadInitialCatalog();
    await refreshProjectsList();
    initialized = true;
    showConnection('');
    if (serial !== selectionSerial) return;

    const savedChat = storage('workbench.last-chat') || storage('debate.last-room');
    let chosenProj = state.projects.find((p) => p.id === storage('workbench.last-project'))?.id;
    let chosenChat = null;

    if (!chosenProj && savedChat) {
      for (const p of state.projects) {
        if ((state.projectChats.get(p.id) || []).some((c) => c.id === savedChat)) {
          chosenProj = p.id;
          chosenChat = savedChat;
          break;
        }
      }
    }
    if (!chosenProj && state.projects.length) {
      chosenProj = state.projects[0].id;
    }

    if (chosenProj) await selectProject(chosenProj, chosenChat);
    else {
      renderWorkspaceChrome();
      renderEmptyState();
      renderInspector(true);
    }
  } catch (err) {
    initialized = false;
    showConnection(err.message + '。正在重试…');
  } finally {
    opening = false;
  }
}

void bootstrap();
