import { api } from './api.js';
import { escapeHtml as esc } from './markdown.js';
import { $, closeModal, openModal, state } from './state.js';

const queue = [];
const last = new Map();
let displaying = false;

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
  queue.push({cid, id:event.id, title:[title, event.text || event.title].filter(Boolean).join(' · ')});
  if (!displaying) showNext();
}

function showNext() {
  const box = $('delivery-toast');
  const item = queue.shift();
  displaying = Boolean(item);
  box.hidden = !item;
  if (!item) return;
  box.querySelector('strong').textContent = item.title;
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
  el.innerHTML = '<strong></strong><button class="btn btn-secondary btn-sm" type="button">查看完成报告</button>';
  el.firstElementChild.textContent = event.text;
  el.lastElementChild.onclick = () => void openReports(event.id);
  return el;
}

function section(label, lines) {
  return '<h4>' + label + '</h4><ul>' + (lines.length ? lines : ['无']).map(line => '<li>' + esc(line) + '</li>').join('') + '</ul>';
}

export function reportHtml(r) {
  const labels = {panel:'终审通过', execution:'按流程出口结束，末步没有独立终审', manual:'人工选择出口', classic:'基础流程交付记录'};
  const blocks = ['<strong>' + esc(labels[r.basis] || r.title) + '</strong>'];
  if (r.goal?.text) blocks.push(section('本次要求', [r.goal.text]));
  if (r.pending?.length) blocks.push(section('未送达的补充', r.pending.map(m => '#' + m.id + ' ' + m.text)));
  for (const v of r.reviews) {
    blocks.push('<section><h3>@' + esc(v.agent) + '</h3>' + section('完成依据', [v.reason]) +
      section('验证范围与结果', v.evidence) + section('遗留问题', v.remaining) + section('未验证事项', v.unverified) + '</section>');
  }
  if (r.basis !== 'panel') blocks.push(section('交付说明', [r.summary || '未提供独立的完成说明。']));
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
    for (const r of reports) picker.add(new Option('#' + r.id + ' · ' + r.title + ' · ' +
      new Date(r.created_at).toLocaleString('zh-CN', {hour12:false}), r.id));
    picker.hidden = false;
    picker.value = id || reports[0].id;
    if (picker.value) await picker.onchange();
    else body.textContent = '该报告已不存在。';
  } catch (err) { body.textContent = err.message; }
}
