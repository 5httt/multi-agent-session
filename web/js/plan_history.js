import { api } from './api.js';
import { escapeHtml, renderMarkdown } from './markdown.js';
import { $, closeModal, openModal, state } from './state.js';

const sources = { discussion: '群聊讨论', workflow: '工作流画布', legacy: '群聊历史' };
const statuses = { approved: '已定稿', consensus: '已达成共识', pending: '待拍板', rejected: '已驳回', superseded: '已被后续版本替代' };

function optionLabel(plan) {
  const timestamp = (plan.created_at || '').replace(/^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d(?:\.\d+)?)$/, '$1T$2Z');
  const date = timestamp && new Date(timestamp);
  const stamp = date && !Number.isNaN(date.getTime())
    ? date.toLocaleString('zh-CN', {year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
  const status = plan.source === 'workflow' && plan.decision_mode === 'manual' ? '人工拍板' : statuses[plan.status] || plan.status;
  return [stamp, sources[plan.source] || plan.source, plan.node_name,
    plan.version != null ? `v${plan.version}` : plan.event_id && `发言 #${plan.event_id}`, status,
    plan.source === 'workflow' && plan.entry_id && `执行 #${plan.entry_id}`,
  ].filter(Boolean).join(' · ');
}

function planHtml(plan) {
  let body = plan.body || '';
  const addendum = plan.addendum || '';
  const suffix = '\n\n用户拍板附言\n' + addendum;
  if (addendum && body.endsWith(suffix)) body = body.slice(0, -suffix.length);
  const addendumHtml = addendum && !body.endsWith(addendum)
    ? `<section><h3 class="ins-label">拍板附言</h3><div class="md-body">${renderMarkdown(addendum)}</div></section>` : '';
  const note = plan.body_source === 'discussion_record'
    ? '<p class="card-actor-role">此版未单独保存定稿正文，以下为当时的讨论记录。</p>' : '';
  return note + `<div class="md-body">${body ? renderMarkdown(body) : '暂无正文。'}</div>` + addendumHtml;
}

export function closePlanHistory() {
  if ($('modal-dialog').querySelector('[data-plan-body]')) closeModal();
}

export async function openPlanHistory() {
  const cid = state.activeChatId;
  if (!cid) return;
  openModal(`<div class="modal-head"><h2 class="modal-title">历次定稿</h2>
    <button class="icon-btn" type="button" aria-label="关闭" data-close-modal>✕</button></div>
    <div class="modal-head" data-plan-list hidden><label class="field-group" style="width:100%">
      <span class="ins-label">历史版本</span><select class="select" data-plan-select></select></label></div>
    <div class="modal-body" data-plan-body aria-live="polite">正在读取定稿…</div>`);
  const dialog = $('modal-dialog');
  const picker = dialog.querySelector('[data-plan-list]');
  const select = dialog.querySelector('[data-plan-select]');
  const body = dialog.querySelector('[data-plan-body]');
  const current = () => body.isConnected && state.view === 'chat' && state.activeChatId === cid;
  dialog.querySelector('[data-close-modal]').onclick = closeModal;
  body.onclick = event => {
    if (event.target.closest('[data-file-path],[data-ref]')) closeModal();
  };
  let revision = 0;
  select.onchange = async () => {
    const version = ++revision;
    body.textContent = '正在读取正文…';
    try {
      const { plan } = await api.getPlanDetail(cid, select.value);
      if (current() && version === revision) body.innerHTML = planHtml(plan);
    } catch (error) {
      if (current() && version === revision) body.textContent = error.status === 404 ? '此版本已不存在。' : error.message;
    }
  };
  try {
    const { plans } = await api.getPlanHistory(cid);
    if (!current()) return;
    if (!plans.length) {
      body.textContent = '本群暂无定稿。';
      return;
    }
    select.innerHTML = plans.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(optionLabel(p))}</option>`).join('');
    select.value = plans[0].id;
    picker.hidden = false;
    await select.onchange();
  } catch (error) {
    if (current()) body.textContent = error.status === 404 ? '请重启工作台以查看历次定稿。' : error.message;
  }
}
