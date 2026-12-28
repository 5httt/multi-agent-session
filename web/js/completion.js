import { api } from './api.js';
import { completionBurst } from './activity_motion.js';
import { escapeHtml as esc } from './markdown.js';
import { $, closeModal, openModal, state } from './state.js';

const queue = [];
const last = new Map();
let displaying = false;
let clockTimer;

function elapsedText(start, end = Date.now()) {
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  const fields = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  return '用时 ' + fields.map(n => String(n).padStart(2, '0')).join(':');
}

// All open views share a clock. Recompute from the timestamp after tab sleep.
function updateClocks() {
  const clocks = document.querySelectorAll('[data-clock-start]');
  for (const clock of clocks) clock.textContent = elapsedText(Number(clock.dataset.clockStart));
  clockTimer = clocks.length ? setTimeout(updateClocks, 1000) : null;
}

export function workflowTimeHtml(timing) {
  if (!Number.isFinite(timing?.started_ms)) return '';
  const {started_ms:start, finished_ms:end} = timing;
  const live = !Number.isFinite(end);
  if (live && !clockTimer && typeof document !== 'undefined') clockTimer = setTimeout(updateClocks, 1000);
  const localTime = ms => new Date(ms).toLocaleString('zh-CN', {hour12:false});
  const title = '开始 ' + localTime(start) + (live ? ' · 含等待和暂停' : ' · 完成 ' + localTime(end));
  return `<span class="workflow-elapsed" title="${esc(title)}"${live ? ` data-clock-start="${start}"` : ''}>${elapsedText(start, live ? Date.now() : end)}</span>`;
}

// SSE covers the open conversation. Sidebar cursors also cover background rooms
// and catch up after reconnect without announcing old deliveries on every load.
export function checkCompletions(chats) {
  for (const chat of chats) {
    const id = chat.completion_id || 0;
    const known = last.get(chat.id);
    if (known == null) last.set(chat.id, id);
    else if (id > known) {
      api.completionReports(chat.id).then(({reports}) => {
        for (const r of reports.reverse()) {
          if (r.id > known) notifyCompletion(chat.id, r, chat.title);
        }
      }).catch(() => {}); // Next sidebar refresh retries without moving the cursor.
    }
  }
}

export function notifyCompletion(cid, event, title = state.chatData?.chat?.title) {
  if (!cid || !event.id || event.id <= (last.get(cid) || 0)) return;
  last.set(cid, event.id);
  const duration = Number.isFinite(event.timing?.finished_ms)
    ? elapsedText(event.timing.started_ms, event.timing.finished_ms) : '';
  queue.push({cid, id:event.id, title:[title, event.text || event.title, duration].filter(Boolean).join(' · ')});
  if (!displaying) showNext();
}

function showNext() {
  const box = $('delivery-toast');
  const item = queue.shift();
  displaying = Boolean(item);
  box.hidden = !item;
  if (!item) return;
  box.querySelector('strong').textContent = item.title;
  completionBurst(box);
  let timer;
  const finish = () => { clearTimeout(timer); showNext(); };
  box.querySelector('[data-report-close]').onclick = finish;
  box.querySelector('[data-report-view]').onclick = () => {
    finish();
    void openReports(item.id, item.cid);
  };
  timer = setTimeout(finish, 12000);
}

export function completionCard(event) {
  const el = document.createElement('article');
  el.className = 'completion-card';
  el.id = 'message-' + event.id;
  el.dataset.completionId = event.id;
  el.innerHTML = `<div class="completion-summary"><strong></strong>${workflowTimeHtml(event.timing)}</div>
    <button class="btn btn-secondary btn-sm" type="button">查看完成报告</button>`;
  el.querySelector('strong').textContent = event.text;
  el.lastElementChild.onclick = () => void openReports(event.id);
  return el;
}

function section(label, lines) {
  return '<h4>' + label + '</h4><ul>' + (lines.length ? lines : ['无']).map(line => '<li>' + esc(line) + '</li>').join('') + '</ul>';
}

export function reportHtml(r) {
  const labels = {panel:'终审通过', execution:'按流程出口结束，末步没有独立终审', manual:'人工选择出口', classic:'基础流程交付记录'};
  const blocks = ['<div class="completion-summary"><strong>' + esc(labels[r.basis] || r.title)
    + '</strong>' + workflowTimeHtml(r.timing) + '</div>'];
  if (r.goal?.text) blocks.push(section('本次要求', [r.goal.text]));
  if (r.pending?.length) blocks.push(section('未送达的补充', r.pending.map(m => '#' + m.id + ' ' + m.text)));
  const work = r.work_reports || [];
  const lastIsWork = r.basis === 'execution' && work.some(w => w.entry_id === r.entry_id);
  if (work.length) {
    const staged = work.some(w => w.stage > 1);
    blocks.push(section('工作汇报 · 执行席位', work.map(w => {
      const stage = staged ? '第 ' + w.stage + ' 阶段 · ' : '';
      const source = w.event_id ? ' · 发言 #' + w.event_id : '';
      return stage + w.name + ' · @' + w.agent + source + '\n' +
        (lastIsWork && work.length === 1 && r.summary ? r.summary : w.text);
    })));
  }
  for (const v of r.reviews) {
    blocks.push('<section><h3>@' + esc(v.agent) + '</h3>' + section('完成依据', [v.reason]) +
      section('验证范围与结果', v.evidence) + section('遗留问题', v.remaining) + section('未验证事项', v.unverified) + '</section>');
  }
  if (r.basis !== 'panel' && !lastIsWork) blocks.push(section('交付说明', [r.summary || '未提供独立的完成说明。']));
  return blocks.join('');
}

export function closeReports() {
  if ($('modal-dialog').querySelector('[data-report-body]')) closeModal();
}

export async function openReports(id, cid = state.activeChatId) {
  if (!cid) return;
  openModal('<div class="modal-head"><h2 class="modal-title">完成报告</h2>' +
    '<button class="icon-btn" type="button" aria-label="关闭" data-close-reports>✕</button></div>' +
    '<div class="modal-body"><select hidden class="select" aria-label="历次完成报告" data-report-picker></select>' +
    '<div data-report-body aria-live="polite">正在读取…</div></div>');
  const dialog = $('modal-dialog');
  dialog.querySelector('[data-close-reports]').onclick = closeModal;
  const picker = dialog.querySelector('[data-report-picker]');
  const body = dialog.querySelector('[data-report-body]');
  let generation = 0;
  picker.onchange = async () => {
    const version = ++generation;
    body.textContent = '正在读取…';
    try {
      const {report} = await api.completionReports(cid, picker.value);
      if (version === generation && body.isConnected) body.innerHTML = reportHtml(report);
    } catch (err) {
      if (version === generation) body.textContent = err.message;
    }
  };
  try {
    const {reports} = await api.completionReports(cid);
    if (!body.isConnected) return;
    if (!reports.length) { body.textContent = '本群暂无完成报告。'; return; }
    for (const r of reports) {
      const duration = r.timing ? ' · ' + elapsedText(r.timing.started_ms, r.timing.finished_ms) : '';
      picker.add(new Option('#' + r.id + ' · ' + r.title + duration + ' · ' +
        new Date(r.created_at).toLocaleString('zh-CN', {hour12:false}), r.id));
    }
    picker.hidden = false;
    picker.value = id || reports[0].id;
    if (picker.value) await picker.onchange();
    else body.textContent = '该报告已不存在。';
  } catch (err) { body.textContent = err.message; }
}
