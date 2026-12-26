import { api } from './api.js';
import { escapeHtml as esc } from './markdown.js';
import { $, closeModal, openModal, state } from './state.js';

const scopeNames = { room:'本群', node:'指定步骤', project:'本项目所有群', all:'所有项目的群' };
const groupNames = { message:'消息与协作', run:'成员执行', entry:'步骤与审查', flow:'工作流', phase:'群聊阶段',
  library:'项目资料', member:'成员与会话', clock:'时间与文件', external:'外部' };
const logStatus = { done:'已执行', error:'执行失败', cooldown:'冷却中', skipped:'已跳过' };
export const actionTemplates = {
  implementation_supplement:{name:'实现补充交给调度', cooldown:0, action:{type:'dispatch_message',
    prompt:'根据分工核对哪些席位需要跟进。'}},
  interval:{name:'每 30 分钟提醒我', seconds:1800, action:{type:'notify_user', prompt:'请查看本群进展'}},
  task_completed:{name:'任务完成后请调度审查', cooldown:0, action:{type:'request_review', prompt:'核对本次交付、验证依据和遗留问题。'}},
  quota:{name:'额度耗尽时尝试候补', action:{type:'takeover'}},
};
const options = (map, selected) => Object.entries(map).map(([k,v]) =>
  `<option value="${esc(k)}" ${k === selected ? 'selected' : ''}>${esc(v)}</option>`).join('');
const btn = (attr, text, cls='btn-secondary') =>
  `<button type="button" class="btn btn-sm ${cls}" ${attr}>${esc(text)}</button>`;
const style = `<style>
  [data-triggers] { font-size:13px; overflow-wrap:anywhere; }
  [data-triggers] .tr-row { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  [data-triggers] .tr-grow { flex:1 1 132px; min-width:0; }
  [data-triggers] .tr-fields { display:grid; gap:12px; grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr)); }
  [data-triggers] .tr-card { padding:12px; border:1px solid var(--border); border-radius:10px; }
  [data-triggers] form { display:grid; gap:14px; min-width:0; }
  [data-triggers] .field-group { min-width:0; font-size:12px; color:var(--text-secondary); }
  [data-triggers] .tr-filter { display:grid; grid-template-columns:1fr 1fr 1.2fr auto; gap:5px; margin-top:8px; align-items:center; }
  [data-triggers] :is(select,input,textarea) { min-width:0; max-width:100%; }
  [data-triggers] select { text-overflow:ellipsis; }
  [data-triggers] .tr-error { color:var(--danger,#cf4529); }
  [data-triggers] .tr-help { font-size:12px; color:var(--text-muted); margin-top:4px; }
  [data-triggers] .tr-head { display:flex; gap:6px; flex-wrap:wrap; align-items:center; justify-content:space-between; }
  [data-triggers] .tr-empty { text-align:center; padding:20px 0; }
</style>`;

function listHtml(data) {
  const rules = data.rules.map(r => `<div class="tr-row tr-card" data-rule="${r.id}">
      <input type="checkbox" aria-label="启用 ${esc(r.name)}" ${r.enabled?'checked':''}>
      <div class="tr-grow"><strong>${esc(r.name)}</strong>
      <div class="tr-help">${esc(r.scope === 'node' ? data.nodes[r.node] || r.node : scopeNames[r.scope])}
        · ${esc(data.events[r.event])} → ${esc(data.actions[r.action.type])}
        ${r.action.target ? '@'+esc(r.action.target) : ''}</div></div>
      ${btn('data-edit','编辑')+btn('data-delete','删除','btn-ghost')}
    </div>`).join('');
  const presets = { failed:'成员失败', stalled:'长时间无进展', rework_repeated:'重复返工', review_stale:'审查文件变化' };
  return `<div class="tr-head"><strong>自定义规则 · ${data.rules.length}</strong>
      <div class="tr-row">${btn('data-log','执行记录')+btn('data-add','＋ 新规则','btn-primary')}</div></div>
    ${rules || '<div class="tr-empty">本群尚无自定义规则。内置提醒在「协作 → 自动提醒」里设置。</div>'}
    <div class="tr-row">快捷设置 ${Object.entries(presets).map(([k,v]) => btn('data-preset="'+k+'"',v)).join('')}</div>`;
}

function logHtml(data) {
  return `<div class="tr-head">${btn('data-list','返回规则')}<strong>本群最近执行</strong>${btn('data-log','刷新')}</div>` +
    (data.log.map(row => `<div class="tr-card"><div class="tr-head"><strong>${esc(row.name)}</strong>
      <span class="${row.status==='error'?'tr-error':''}">${esc(logStatus[row.status])}</span></div>
      <div class="tr-help">${new Date(row.created*1000).toLocaleString()} · ${esc(data.events[row.event])}
        ${row.source ? ' · ' + esc(row.source) : ''}</div>
      <div>${esc(row.detail)}</div></div>`).join('') || '<div class="tr-empty">还没有执行记录</div>');
}

function filterHtml(data, c={}) {
  return `<div class="tr-filter">
    <select class="select" name="filter-field" aria-label="筛选字段">${options(data.filters,c.field)}</select>
    <select class="select" name="filter-op" aria-label="比较方式">${options(data.operators,c.op)}</select>
    <input class="input" name="filter-value" required maxlength="256" placeholder="匹配值" value="${esc(c.value || '')}">
    ${btn('data-remove-filter aria-label="移除此条件"','✕','btn-ghost')}</div>`;
}

function editor(data, rule, cid) {
  const scope = rule.scope || 'room', a = rule.action || {}, conditions = rule.conditions || {all:[]};
  const nodes = {...data.nodes}, seats = {'':'使用默认席位'};
  if (rule.node && !nodes[rule.node]) nodes[rule.node] = rule.node;
  for (const seat of [...data.seats, a.target].filter(Boolean)) seats[seat] = '@' + seat;
  return `<form data-id="${rule.id || ''}">
    <div class="tr-head">${btn('data-list','返回规则')}<label><input type="checkbox" name="enabled" ${rule.enabled===false?'':'checked'}> 启用</label></div>
    <label class="field-group">规则名称<input class="input" name="name" maxlength="80" value="${esc(rule.name || '')}" placeholder="留空使用事件名"></label>
    <div class="tr-fields">
      <label class="field-group">适用范围<select class="select" name="scope">${options(scopeNames,scope)}</select></label>
      <label class="field-group" data-node>步骤<select class="select" name="node" required>
        ${Object.keys(nodes).length ? options(nodes,rule.node) : '<option value="">先保存画布步骤</option>'}</select></label>
      <label class="field-group">发生以下事件<select class="select" name="event">
        ${Object.entries(data.groups).map(([group,keys]) => `<optgroup label="${groupNames[group]}">${options(Object.fromEntries(keys.map(k=>[k,data.events[k]])),rule.event || 'failed')}</optgroup>`).join('')}
      </select></label>
      <label class="field-group" data-seconds>计时秒数<input class="input" type="number" name="seconds" min="1" max="31536000" required value="${esc(rule.seconds || 300)}"></label>
      <label class="field-group" data-file>项目文件<input class="input" name="path" required maxlength="512" value="${esc(rule.path || '')}" placeholder="如 src/api.py"></label>
      <label class="field-group" data-at>本机时间<input class="input" name="at" required data-initial="${esc(rule.at || '')}"></label>
    </div>
    <div class="tr-help" data-external>向本机 POST /api/chats/${esc(cid)}/signals，正文带 request_id、name 和 text。</div>
    <div class="tr-card">
      <div class="tr-head"><select class="select" name="logic" aria-label="匹配方式" style="width:auto">
        ${options({all:'满足全部条件', any:'满足任一条件'},Object.keys(conditions)[0])}</select>
        ${btn('data-add-filter','＋ 条件')}</div>
      <div data-filters>${Object.values(conditions)[0].map(c=>filterHtml(data,c)).join('')}</div>
    </div>
    <div class="tr-fields">
      <label class="field-group">执行动作<select class="select" name="action">${options(data.actions,a.type)}</select></label>
      <label class="field-group" data-target>负责席位<select class="select" name="target">${options(seats,a.target)}</select></label>
      <label class="field-group">冷却秒数<input class="input" type="number" name="cooldown" min="0" max="31536000" required value="${esc(rule.cooldown ?? 60)}"></label>
    </div>
    <label class="field-group" data-prompt>提醒或任务说明<textarea class="textarea" name="prompt" maxlength="2000" rows="2">${esc(a.prompt || '')}</textarea></label>
    <div data-impact class="tr-help"></div>
    <button type="submit" class="btn btn-primary">保存规则</button>
  </form>`;
}

function update(form) {
  const f = form.elements, action=f.action.value, event=f.event.value;
  const visible = (attr,on) => {
    const group=form.querySelector('[data-'+attr+']');
    group.hidden=!on;
    const control=group.querySelector('input,select,textarea');
    if (control) control.disabled=!on;
  };
  visible('target',['invoke_agent','dispatch_message','request_review','create_task','assign_task','takeover'].includes(action));
  f.target.required=action==='assign_task';
  f.target.options[0].textContent=({create_task:'待分配',assign_task:'请选择负责人',takeover:'按候补顺序'})[action] || '使用调度席位';
  visible('prompt', !['record_only','pause','retry','takeover'].includes(action));
  visible('node', f.scope.value==='node');
  visible('seconds',['interval','elapsed','no_output','stalled','waiting'].includes(event));
  visible('at',['deadline','daily'].includes(event));
  visible('file',['file_changed','review_stale'].includes(event));
  visible('external',event==='external');
  if (!f.at.disabled && f.at.type !== (event==='daily'?'time':'datetime-local')) {
    f.at.type=event==='daily'?'time':'datetime-local';
    f.at.value=f.at.dataset.initial;
  }
  form.querySelector('[data-impact]').textContent = [
    ['all','project'].includes(f.scope.value) ? '此范围内的每个群将分别执行规则。' : '',
    ['retry','takeover','invoke_agent','request_review'].includes(action) ? '此动作可能自动调用模型并消耗额度。' : '',
    ['retry','takeover'].includes(action) ? '仅对限流、额度或服务故障生效。' : '',
    action==='assign_task' && !event.startsWith('task_') ? '在说明开头指定任务编号，如 T12。' : '',
    event==='interval' ? '工作台运行期间循环计时，停机期间错过的周期合并一次。' : '',
    event==='implementation_supplement' && action==='dispatch_message' ? '下次向该席位派发时附上补充编号，不另开对话。' : '',
  ].join(' ');
}

function config(form) {
  const f=form.elements;
  const rows=Array.from(form.querySelectorAll('.tr-filter'),el => {
    const [field,op,value]=Array.from(el.querySelectorAll('input,select'),c=>c.value);
    return {field,op,value};
  });
  const rule={scope:f.scope.value,event:f.event.value,action:{type:f.action.value},cooldown:+f.cooldown.value,
    enabled:f.enabled.checked,conditions:{[f.logic.value]:rows}};
  if (f.name.value.trim()) rule.name=f.name.value.trim();
  for (const k of ['path','seconds','at','node']) if (!f[k].disabled) rule[k]=k==='seconds'?+f[k].value:f[k].value;
  for (const k of ['target','prompt']) if (!f[k].disabled && f[k].value.trim()) rule.action[k]=f[k].value.trim();
  return rule;
}

export function closeTriggers() {
  if ($('modal-dialog').querySelector('[data-triggers]')) closeModal();
}

export async function openTriggers(template) {
  const cid = state.activeChatId;
  if (!cid) return;
  openModal(style + `<div class="modal-head"><h2 class="modal-title">事件触发器</h2>
    <button class="icon-btn" type="button" aria-label="关闭" data-close-triggers>✕</button></div>
    <div class="modal-body" data-triggers>正在读取规则…</div>`);
  const dialog=$('modal-dialog'), body=dialog.querySelector('[data-triggers]');
  const current=()=>body.isConnected && state.activeChatId===cid;
  dialog.querySelector('[data-close-triggers]').onclick=closeModal;
  let data, busy=false;
  const run=async fn=>{
    if (busy || !current()) return;
    busy=true;
    body.querySelector('[role=alert]')?.remove();
    try {await fn();}
    catch(e){
      if(current()){
        const msg=document.createElement('div');
        msg.setAttribute('role','alert'); msg.className='tr-error'; msg.textContent=e.message;
        body.prepend(msg); body.scrollTop=0;
      }
    }
    finally {busy=false;}
  };
  const refresh=async (log=false)=>{
    data=await api.triggers(cid);
    if (current()) body.innerHTML=log ? logHtml(data) : listHtml(data);
  };
  body.onclick=e=>{
    const b=e.target.closest('button[type=button]');
    if(!b)return;
    void run(async()=>{
      const id=b.closest('[data-rule]')?.dataset.rule;
      if(b.hasAttribute('data-log')) return refresh(true);
      if(b.hasAttribute('data-list')) return refresh();
      if(b.hasAttribute('data-delete')){
        if(!b.dataset.confirm){b.dataset.confirm='yes'; b.textContent='确认删除';return;}
        await api.triggers(cid,'DELETE',id); return refresh();
      }
      if (b.hasAttribute('data-add-filter')) {
        body.querySelector('[data-filters]').insertAdjacentHTML('beforeend',filterHtml(data)); return;
      }
      if (b.hasAttribute('data-remove-filter')) {b.closest('.tr-filter').remove();return;}
      const rule=id ? data.rules.find(r=>String(r.id)===id) : {event:b.dataset.preset};
      body.innerHTML=editor(data,rule,cid);
      update(body.querySelector('form'));
      body.scrollTop=0;
    });
  };
  body.onchange=e=>{
    const row=e.target.closest('[data-rule]');
    if(row) {
      const checked=e.target.checked;
      void run(async()=>{
        try{await api.triggers(cid,'PATCH',row.dataset.rule,{enabled:checked});}
        catch(err){e.target.checked=!checked;throw err;}
        await refresh();
      });
    } else if (e.target.form) update(e.target.form);
  };
  body.onsubmit=e=>{
    e.preventDefault();
    void run(async()=>{
      const id=e.target.dataset.id;
      await api.triggers(cid,id?'PATCH':'POST',id,config(e.target));
      await refresh();
    });
  };
  await run(async()=>{
    await refresh();
    if (!current() || !Object.hasOwn(actionTemplates,template)) return;
    const preset=actionTemplates[template];
    const existing=data.rules.find(r=>r.scope==='room' && r.event===template &&
      (!preset.seconds || r.seconds===preset.seconds) &&
      r.action.type===preset.action.type && !r.action.target && !Object.values(r.conditions || {}).flat().length);
    body.innerHTML=editor(data,existing || {event:template,...preset},cid);
    update(body.querySelector('form'));
    if (existing) {
      body.insertAdjacentHTML('afterbegin','<div class="tr-help">本群已有同类规则，正在编辑原规则。</div>');
    }
  });
}
