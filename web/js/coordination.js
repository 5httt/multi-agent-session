import { api } from './api.js';
import { escapeHtml as esc } from './markdown.js';
import { $, closeModal, openModal, state, RUN_STATUS_LABELS, getActiveRuns, runLabel } from './state.js';
import { openTriggers, actionTemplates } from './triggers.js';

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

let currentFlow;
let updatePanel;

function clock(seconds) {
  const d = new Date(seconds * 1000);
  return d.toLocaleString('zh-CN', {month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit', hour12:false});
}

export function renderCoordinationBar(view, flow) {
  const bar = $('collaboration-bar');
  currentFlow = flow;
  bar.hidden = !view?.chat || view.chat.id !== state.activeChatId;
  if (bar.hidden) return;
  const {open_tasks: tasks, pending_requests: pending, enabled_count: count} = view.coordination_summary || {};
  const listed = state.projectChats.get(state.activeProjectId)?.find(c=>c.id===view.chat.id);
  const latest = view.coordination_summary?.latest_muted ||
    (listed?.ignored_attention && ['failure','stalled','rework_repeated'].includes(view.latest_activity?.preset))
    ? null : view.latest_activity;
  const work = getActiveRuns(view.runs).map(r=>'@'+(r.participant_id || r.actor)+' '+runLabel(r));
  const summary = $('co-summary');
  summary.dataset.tab = latest ? 'activity' : 'tasks';
  summary.setAttribute('aria-label',latest ? '查看协作动态' : '查看分工与任务');
  const event = latest && [clock(latest.created), latest.source, latest.detail].join(' · ');
  const text = [work.join(' / '),event].filter(Boolean).join('　') || '查看团队分工与任务';
  summary.title = text;
  summary.textContent = text;
  $('co-open-requests').hidden = !pending;
  $('co-open-requests').textContent = pending ? pending+' 待答复' : '';
  $('co-task-count').hidden = !tasks;
  $('co-task-count').textContent = tasks ? tasks+' 项' : '';
  $('co-open-hooks').hidden = count == null;
  $('co-hook-count').textContent = String(count ?? '');
  updatePanel?.(view);
}

function assignments() {
  const {runs=[], participants=[]} = state.chatData || {};
  const active = runs.filter(r=>['queued','running','stopping','waiting_user'].includes(r.status));
  const flow = currentFlow;
  const rows = [];
  if (flow?.graph) {
    const entries = new Map((flow.entries || []).filter(e=>e.revision==null || e.revision===flow.revision)
      .map(e=>[e.node_id,e]));
    for(const raw of flow.graph.nodes) {
      if(['start','end'].includes(raw.kind)) continue;
      const node={...raw,...flow.nodes?.[raw.id]}, e=entries.get(raw.id);
      const owners = e?.reviewing ? [e.reviewer] : e?.members || node.agents || [];
      rows.push([e?.node_name || node.name || node.id, owners, e?.status, e?.reviewing ? '审查选线' : '']);
    }
  } else if (!flow?.loading) {
    const roles = state.discussion?.assignments || {};
    const seats = participants.filter(p=>p.in_discussion).map(p=>p.id);
    if(seats.length) rows.push(['方案讨论',seats]);
    for(const [key,title] of [['backend','后端实现'],['frontend','前端实现'],['review','代码审查']]) {
      if(roles[key]) rows.push([title,[roles[key]]]);
    }
  }
  const label=flow?.id?'本次运行分工':flow?.graph?'本群默认流程分工':'本群分工';
  const items = rows.map(([title,owners,status,action])=>`<div class="co-assignment">
    <span>${esc(title)}</span><span>${owners.length ? esc(owners.map(id=>'@'+id).join('、')) : '—'}</span>
    ${status ? `<span class="co-state" data-status="${esc(status)}">${esc(action || RUN_STATUS_LABELS[status] || status)}</span>` : ''}
    </div>`).join('');
  return `<section data-co-assignments>
    <div class="co-section">${label}</div>
    ${items || `<div class="co-sub">${flow?.loading?'正在读取运行分工…':'未分配工作，成员可在「配置」中设置。'}</div>`}
    ${active.length ? `<div class="co-active">${active.map(r=>esc('@'+(r.participant_id || r.actor)+' · '+runLabel(r)+' · '+RUN_STATUS_LABELS[r.status])).join('　')}</div>` : ''}
  </section>`;
}

function reminders(data) {
  return `<section class="co-list"><div class="co-section">本群内置提醒</div>
    <div class="co-sub">事件发生时显示在协作栏。只记录公开动态，不调用模型。</div>
    ${data.presets.map(p=>`<label data-builtin="${esc(p.id)}" class="co-reminder">
      <span><strong>${esc(p.name)}</strong><span class="co-sub">${esc(p.description)}</span></span>
      <input type="checkbox" role="switch" aria-label="${esc(p.name)}" ${p.enabled?'checked':''}></label>`).join('')}
    </section>
    <section><div class="co-section">按需加动作</div>
      <div class="co-sub">已填好触发条件与动作，确认保存后生效。</div>
      <div class="co-row co-templates">${Object.entries(actionTemplates).map(([key,r])=>
        button('data-template="'+key+'"',r.name)).join('')}</div>
    </section>`;
}

function activity(data) {
  const labels={done:'已执行',skipped:'已跳过',cooldown:'冷却中',error:'执行失败'};
  const items=[...data.activity,...data.log].sort((a,b)=>b.created-a.created).slice(0,80);
  return items.length ? items.map(row=>`<div class="co-event">
    <div class="co-row"><strong>${esc(row.name)}</strong>
    <span class="co-sub co-grow">${esc(row.source)}</span><time>${clock(row.created)}</time></div>
    <div>${row.status ? esc(labels[row.status] || row.status)+' · ' : ''}${esc(row.detail)}</div></div>`).join('')
    : '<div class="co-empty">暂无协作动态。新提醒和规则执行记录会显示在这里。</div>';
}

function overview(data, hooks, tab) {
  const tasks = data.tasks.filter(t=>t.status!=='cancelled');
  const done = tasks.filter(t=>t.status==='completed').length;
  const seat = hooks.effective_coordinator ? '@'+hooks.effective_coordinator+(data.coordinator?'':'（跟随审查）') : '未分配';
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
  const count = hooks.presets.filter(p=>p.enabled).length;
  const tabs = {tasks:'分工与任务',requests:'协作消息 '+data.requests.length,presets:'自动提醒 '+count,activity:'动态'};
  const current = tab==='tasks' ? assignments() + `<div class="co-row"><strong class="co-grow">协作任务${tasks.length ? ' · 已完成 '+done+' / '+tasks.length : ''}</strong>
      ${button('data-create','＋ 任务','btn-secondary')}</div>
      ${tasks.length ? `<div class="co-bar"><div style="width:${100*done/tasks.length}%"></div></div>` : ''}
      ${taskRows || '<div class="co-sub">可另外添加跨步骤任务，指定负责人和前置任务。</div>'}` :
    tab==='requests' ? (requests || '<div class="co-empty">暂无成员间的协作请求。</div>') :
    tab==='presets' ? reminders(hooks) : `<section data-co-feed>${activity(hooks)}</section>`;
  return `<div class="co-row co-meta">
      <span class="co-grow"><strong>调度 · ${esc(seat)}</strong>
        <span class="co-sub">成员主动协作${data.enabled?'已开启':'已关闭'}</span></span>
      ${button('data-settings','设置')+button('data-reports-open','完成报告')}</div>
    <div class="co-tabs">${Object.entries(tabs).map(([id,title])=>
      button('data-co-tab="'+id+'" aria-pressed="'+(id===tab)+'"',title,'btn-ghost')).join('')}</div>
    ${current}
    <div class="co-row co-footer">${button('data-triggers-open','事件触发器 · '+hooks.rules.filter(r=>r.enabled).length+' 条自定义规则','btn-ghost')}
      <span class="co-grow"></span>${button('data-refresh','刷新','btn-ghost')}</div>`;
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

export async function openCoordination(tab='tasks') {
  const cid=state.activeChatId;
  if(!cid)return;
  openModal(style+`<div class="modal-head"><h2 class="modal-title">群聊协作</h2>
    <button type="button" class="icon-btn" aria-label="关闭" data-close-coordination>✕</button></div>
    <div class="modal-body" data-coordination>正在读取任务…</div>`);
  const dialog=$('modal-dialog'),body=dialog.querySelector('[data-coordination]');
  dialog.querySelector('[data-close-coordination]').onclick=closeModal;
  let data, hooks, busy=false;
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
  function draw() {
    body.innerHTML=overview(data,hooks,tab);
  }
  const refresh=async changes=>{
    if (changes) {
      data=await api.coordination(cid,changes);
      if(changes.action==='settings' && current()) hooks=await api.triggers(cid);
    } else {
      [data,hooks]=await Promise.all([api.coordination(cid),api.triggers(cid)]);
    }
    if (!current())return;
    hooks.presets ??= [];
    hooks.activity ??= [];
    draw();
    if (state.chatData?.chat?.id===cid) {
      state.chatData.coordination_summary = {
        pending_requests:data.requests.filter(r=>r.status==='pending').length,
        open_tasks:data.tasks.filter(t=>!['completed','cancelled'].includes(t.status)).length,
        enabled_count:hooks.presets.filter(p=>p.enabled).length,
      };
      if ((hooks.activity[0]?.id || 0) > (state.chatData.latest_activity?.id || 0)) {
        state.chatData.latest_activity=hooks.activity[0];
      }
      state.chatData.coordination_summary.latest_muted=hooks.presets.some(
        p=>p.id===state.chatData.latest_activity?.preset && !p.enabled);
      renderCoordinationBar(state.chatData,currentFlow);
    }
  };
  updatePanel = view=>{
    if(!current()) {updatePanel=null;return;}
    if(!data || !hooks || body.querySelector('form'))return;
    const latest = view.latest_activity;
    const feed = body.querySelector('[data-co-feed]');
    if(latest && latest.id > (hooks.activity[0]?.id || 0)) {
      hooks.activity=[latest,...hooks.activity].slice(0,80);
      if(feed) {
        feed.innerHTML=activity(hooks);
        // More than one event may share a single SSE update.
        void api.triggers(cid).then(fresh=>{
          if(!current() || !feed.isConnected || fresh.activity?.[0]?.id < hooks.activity[0]?.id)return;
          hooks.activity=fresh.activity ?? hooks.activity;
          hooks.log=fresh.log;
          feed.innerHTML=activity(hooks);
        }).catch(()=>{}); // The latest item and manual refresh remain usable offline.
      }
    }
    const section = body.querySelector('[data-co-assignments]');
    if (section) {
      const html = assignments();
      if(section.outerHTML!==html) section.outerHTML=html;
    }
  };
  body.onchange=e=>{
    const box=e.target, id=box.closest('[data-builtin]')?.dataset.builtin;
    if(!id)return;
    if(busy){box.checked=!box.checked;return;}
    void run(async()=>{
      box.disabled=true;
      try {
        const result=await api.setReminder(cid,id,box.checked);
        if(!current())return;
        hooks.presets.find(p=>p.id===id).enabled=result.enabled;
        const n=hooks.presets.filter(p=>p.enabled).length;
        body.querySelector('.co-tabs [data-co-tab=presets]').textContent='自动提醒 '+n;
        if(state.chatData?.coordination_summary) {
          state.chatData.coordination_summary.enabled_count=n;
          if(state.chatData.latest_activity?.preset===id)state.chatData.coordination_summary.latest_muted=!result.enabled;
          renderCoordinationBar(state.chatData,currentFlow);
        }
        $('co-hook-count').textContent=String(n);
      } catch(err) {box.checked=!box.checked;throw err;}
      finally {box.disabled=false;}
    });
  };
  body.onclick=e=>{
    const b=e.target.closest('button[type=button]');
    if(!b)return;
    void run(async()=>{
      if(b.hasAttribute('data-triggers-open') || b.dataset.template) return openTriggers(b.dataset.template);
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
      if(b.dataset.coTab || b.hasAttribute('data-tasks')) {
        tab=b.dataset.coTab || 'tasks';
        if(tab==='activity' || tab==='requests') await refresh(); else draw();
        body.scrollTop=0;
        return;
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
      tab='tasks';
      await refresh(change(e.target));
    });
  };
  await run(refresh);
}
