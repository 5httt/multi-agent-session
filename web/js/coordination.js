import { api } from './api.js';
import { escapeHtml as esc } from './markdown.js';
import { $, closeModal, openModal, state } from './state.js';
import { openTriggers } from './triggers.js';

const taskLabels = { pending:'待处理', running:'进行中', blocked:'等待依赖', completed:'已完成', cancelled:'已取消' };
const requestLabels = { pending:'待答复', open:'待答复', delivered:'已送达', answered:'已回复', completed:'已完成',
  failed:'发送失败', cancelled:'已取消', waiting:'等待中', sent:'已发送' };
const button = (attr, title, cls='btn-secondary') =>
  `<button type="button" class="btn btn-sm ${cls}" ${attr}>${esc(title)}</button>`;
const option = (key, name, selected) => `<option value="${esc(key)}" ${key===selected?'selected':''}>${esc(name)}</option>`;
const ownerOptions = (members, id, fallback) => option('',fallback,!id?'':id) + members.map(m =>
  option(m.id, '@' + m.id + (m.display_tag && m.display_tag!==m.id?' · '+m.display_tag:''), id)).join('') +
  (id && !members.some(m=>m.id===id) ? option(id,'@'+id+'（已移除）',id) : '');

const style = `<style>
  [data-coordination] { font-size:13px; overflow-wrap:anywhere; }
  [data-coordination] .co-row { display:flex; align-items:center; gap:7px; flex-wrap:wrap; }
  [data-coordination] .co-grow { flex:1 1 120px; min-width:0; }
  [data-coordination] .co-card { border:1px solid var(--border); padding:12px; border-radius:10px; }
  [data-coordination] .co-card p { white-space:pre-wrap; margin:6px 0 0; }
  [data-coordination] .co-sub { color:var(--text-muted); font-size:12px; }
  [data-coordination] .co-state { background:var(--surface-subtle); font-size:12px; padding:3px 7px; border-radius:7px; }
  [data-coordination] .co-state[data-status=completed] { color:var(--gpt); background:var(--gpt-soft); }
  [data-coordination] .co-state[data-status=running] { color:var(--gemini); background:var(--gemini-soft); }
  [data-coordination] .co-state[data-status=blocked] { color:var(--claude); background:var(--claude-soft); }
  [data-coordination] .co-bar { height:5px; background:var(--border); border-radius:6px; margin-top:8px; }
  [data-coordination] .co-bar div { height:100%; border-radius:6px; background:var(--gpt); }
  [data-coordination] form { display:grid; gap:12px; min-width:0; }
  [data-coordination] .field-group { min-width:0; }
  [data-coordination] :is(input,textarea,select) { min-width:0; max-width:100%; }
  [data-coordination] .co-deps { display:grid; max-height:140px; gap:6px; overflow:auto; }
  [data-coordination] [role=alert] { color:var(--danger,#cf4529); }
</style>`;

function overview(data, showRequests) {
  const tasks = data.tasks.filter(t=>t.status!=='cancelled');
  const done = tasks.filter(t=>t.status==='completed').length;
  const seat = data.coordinator ? '@'+data.coordinator : '跟随审查席位';
  const taskRows = data.tasks.map(t=>`<div class="co-card" data-task="${esc(t.id)}">
    <div class="co-row"><span class="co-sub">T${esc(t.id)}</span><strong class="co-grow">${esc(t.title)}</strong>
      <span class="co-state" data-status="${esc(t.status)}">${esc(taskLabels[t.status] || t.status)}</span>
      ${button('data-edit','编辑','btn-ghost')}</div>
    <div class="co-sub">${t.owner ? '@'+esc(t.owner) : '待分配'}
      ${t.dependencies.length ? ' · 依赖 ' + t.dependencies.map(id=>'T'+esc(id)).join('、') : ''}</div>
    ${t.summary ? `<p>${esc(t.summary)}</p>` : ''}
    ${t.artifacts.length ? `<details><summary>产物 · ${t.artifacts.length}</summary><p>${esc(t.artifacts.join('\n'))}</p></details>` : ''}
  </div>`).join('');
  const requests = data.requests.map(r=>`<div class="co-card">
    <div class="co-row"><strong class="co-grow">${esc(r.sender)} → ${esc(r.target)}</strong>
      <span class="co-state">${esc(requestLabels[r.status] || r.status)}</span></div>
    <p>${esc(r.text)}</p>${r.answer ? `<p class="co-sub">答复 · ${esc(r.answer)}</p>` : ''}
    ${r.status === 'pending' ? button('data-cancel-request="'+esc(r.id)+'"','取消请求','btn-ghost') : ''}
  </div>`).join('');
  return `<div class="co-row"><div class="co-grow">成员主动协作${data.enabled?'已开启':'已关闭'}
      <div class="co-sub">调度 · ${esc(seat)}</div></div>${button('data-settings','设置')}</div>
    <div class="co-row">${button('data-triggers-open','事件触发器') + button('data-reports-open','完成报告')}
      <span class="co-grow" style="flex-basis:0"></span>${button('data-refresh','刷新','btn-ghost')}</div>
    <div class="co-row">
      ${button('data-tasks','任务 '+data.tasks.length,showRequests?'btn-ghost':'btn-secondary')}
      ${button('data-requests','协作消息 '+data.requests.length,showRequests?'btn-secondary':'btn-ghost')}
      <span class="co-grow" style="flex-basis:0"></span>
      ${showRequests ? '' : button('data-create','＋ 任务','btn-primary')}
    </div>
    ${showRequests ? requests || '<div class="co-sub">暂无成员间的协作消息。</div>' :
      (tasks.length ? `<div class="co-sub">已完成 ${done} / ${tasks.length} 项
        <div class="co-bar"><div style="width:${100*done/tasks.length}%"></div></div></div>` : '') +
      (taskRows || '<div class="co-sub">添加任务，指定负责人和前置任务。</div>')}
  `;
}

function edit(data, mode, task) {
  const settings=mode==='settings';
  const dependencies = data.tasks.filter(t=>t.status!=='cancelled').map(t =>
    `<label><input type="checkbox" name="dependency" value="${esc(t.id)}"> T${esc(t.id)} · ${esc(t.title)}</label>`).join('');
  const status=task?.status==='blocked'?'pending':task?.status;
  const html = settings ? `
    <label><input type="checkbox" name="enabled" ${data.enabled?'checked':''}> 允许成员主动协作</label>
    <div class="co-sub">开启后，成员可发送协作消息、提出问题或分派任务。</div>
    <label class="field-group">调度席位<select name="coordinator" class="select">
      ${ownerOptions(data.members,data.coordinator,'跟随审查席位')}</select></label>`
    : `${task ? `<strong>T${esc(task.id)} · ${esc(task.title)}</strong>` :
        '<label class="field-group">任务说明<textarea class="textarea" name="title" rows="2" required></textarea></label>'}
      <label class="field-group">负责人<select name="owner" class="select">
        ${ownerOptions(data.members,task?.owner,'待分配')}</select></label>
      ${task ? `<label class="field-group">当前进度<select name="status" class="select">
          ${Object.entries(taskLabels).filter(([s])=>s!=='blocked').map(([k,v])=>option(k,v,status)).join('')}</select></label>
        ${task.dependencies.length ? '<div class="co-sub">前置任务 · '+task.dependencies.map(id=>'T'+esc(id)).join('、')+'</div>' : ''}
        <label class="field-group">进展或验收说明<textarea class="textarea" name="summary" rows="3">${esc(task.summary)}</textarea></label>
        <label class="field-group">产物（每行一条）<textarea class="textarea" name="artifacts" rows="3">${esc(task.artifacts.join('\n'))}</textarea></label>`
        : dependencies ? `<div class="co-deps">前置任务（可选）${dependencies}</div>` : ''}`;
  return `<form data-action="${mode}" data-id="${esc(task?.id)}">${html}
    <div class="co-row">${button('data-tasks','取消')}
    <button type="submit" class="btn btn-primary">${mode==='create_task'?'创建任务':'保存'}</button></div></form>`;
}

function change(form) {
  const action=form.dataset.action, f=form.elements;
  if(action==='settings') return {action,enabled:f.enabled.checked,coordinator:f.coordinator.value};
  const owner=f.owner.value;
  if(action==='create_task') return { action, owner, title:f.title.value.trim(),
    dependencies:Array.from(form.querySelectorAll('[name=dependency]:checked'), el=>Number(el.value)) };
  return {action, owner, id:Number(form.dataset.id), status:f.status.value, summary:f.summary.value.trim(),
    artifacts:f.artifacts.value.split('\n').map(s=>s.trim()).filter(Boolean)};
}

export function closeCoordination() {
  if ($('modal-dialog').querySelector('[data-coordination]')) closeModal();
}

export async function openCoordination() {
  const cid=state.activeChatId;
  if(!cid)return;
  openModal(style+`<div class="modal-head"><h2 class="modal-title">群聊协作</h2>
    <button type="button" class="icon-btn" aria-label="关闭" data-close-coordination>✕</button></div>
    <div class="modal-body" data-coordination>正在读取任务…</div>`);
  const dialog=$('modal-dialog'),body=dialog.querySelector('[data-coordination]');
  dialog.querySelector('[data-close-coordination]').onclick=closeModal;
  let data, showRequests=false, busy=false;
  const current=()=>body.isConnected && state.activeChatId===cid;
  const run=async fn=>{
    if(busy || !current())return;
    busy=true;
    body.querySelector('[role=alert]')?.remove();
    try {await fn();}
    catch(e){
      if(current()) {
        const error=document.createElement('div');
        error.setAttribute('role','alert');error.textContent=e.message;body.prepend(error);body.scrollTop=0;
      }
    }
    finally {busy=false;}
  };
  const refresh=async changes=>{
    data=await api.coordination(cid,changes);
    if(current()) body.innerHTML=overview(data,showRequests);
  };
  body.onclick=e=>{
    const b=e.target.closest('button[type=button]');
    if(!b)return;
    void run(async()=>{
      if(b.hasAttribute('data-triggers-open')) return openTriggers();
      if(b.hasAttribute('data-reports-open')) {
        const { openReports }=await import('./completion.js');
        if(current()) return openReports();
        return;
      }
      if(b.hasAttribute('data-refresh')) return refresh();
      if(b.dataset.cancelRequest){
        if(!b.dataset.confirm){b.dataset.confirm='yes';b.textContent='确认取消';return;}
        return refresh({action:'cancel_request',id:Number(b.dataset.cancelRequest)});
      }
      if(b.hasAttribute('data-tasks') || b.hasAttribute('data-requests')) {
        showRequests=b.hasAttribute('data-requests');
        body.innerHTML=overview(data,showRequests); return;
      }
      const id=b.closest('[data-task]')?.dataset.task;
      const task=data.tasks.find(t=>String(t.id)===id);
      const mode=b.hasAttribute('data-settings')?'settings':task?'update_task':'create_task';
      body.innerHTML=edit(data,mode,task);
      body.scrollTop=0;
    });
  };
  body.onsubmit=e=>{
    e.preventDefault();
    void run(async()=>{
      showRequests=false;
      await refresh(change(e.target));
    });
  };
  await run(refresh);
}
