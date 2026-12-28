'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state, toast } = require('../web/js/state.js');
const { api } = require('../web/js/api.js');
const { resetWorkflowForChat, loadWorkflowForChat, codeWorkflowOverview, initWorkflowCanvas, refreshWorkflowRun,
  openWorkflowMergeReview, submitWorkflowAction, mergeCountdownHtml, workflowPlaybackHtml } = require('../web/js/workflow_canvas.js');

const tick = () => new Promise(resolve => setImmediate(resolve));
function sample(name, revision = 3) {
  return { revision, graph: { name, nodes: [{ id: 'work', kind: 'step', name, task: 'initial', position: { x: 50, y: 60 } }], edges: [] } };
}

// Exercise the canvas's actual input, save and reload handlers without starting a server.
function editor(t, methods = {}) {
  const previous = { workspaceMode: state.workspaceMode, activeChatId: state.activeChatId, chatData: state.chatData, agents: state.agents };
  const requests = [];
  const node = { dataset: { wfNode: 'work' } };
  const template = { dataset: { wfEmptyApply: 'starter' } };
  const agent = { dataset: { wfiJoinAgent: 'gpt' } };
  const removed = { dataset: { wfiRemoveMissing: 'workbuddy' } };
  const execution = ['single','worktree'].map(wfiExecution => ({ dataset: { wfiExecution } }));
  const listeners = {};
  const root = {
    querySelectorAll: selector => ({ '[data-wf-node]': [node], '[data-wf-empty-apply]': [template], '[data-wfi-join-agent]': [agent],
      '[data-wfi-remove-missing]': [removed], '[data-wfi-execution]': execution }[selector] || []),
    querySelector(selector) {
      if (selector === '#wf-inspector') return this;
      return ['#wfi-task', '#wfi-merge-agent', '#wf-btn-save', '#wf-btn-apply', '#wf-btn-start', '#wf-btn-new', '#wf-btn-reload', '#wfi-add-chat-seat'].includes(selector)
        ? { addEventListener: (_, handle) => { listeners[selector] = handle; } } : null;
    },
  };
  const toastBox = {}, badge = {}, backdrop = {}, cancel = {};
  const fields = { '#wfs-form': {}, '#wfs-err': {}, '#wfs-submit': {}, '#wfs-ref-mode': {}, '#wfs-input': { value: '' },
    '#wf-merge-confirm': {}, '#wf-merge-error': {}, '#wf-merge-hold': {}, '#wf-merge-form': { isConnected: true } };
  const dialog = {
    querySelector: selector => fields[selector] || null,
    querySelectorAll: selector => selector === '[data-close-modal]' ? [cancel] : [],
  };
  global.document = {
    getElementById: id => ({ 'workflow-workspace': root, toast: toastBox, 'workflow-mode-badge': badge,
      'modal-dialog': dialog, 'modal-backdrop': backdrop }[id] || null),
    querySelector: () => null,
  };
  t.after(() => {
    clearTimeout(toast._t);
    initWorkflowCanvas({ onOpenAddSeat: () => {} });
    resetWorkflowForChat(null);
    Object.assign(state, previous);
    delete global.document;
  });
  const mocks = {
    listWorkflowModules: async () => ({}), listWorkflows: async () => ({}),
    listWorkflowRuns: async () => ({}), getWorkflowDraft: async cid => sample(cid),
    validateWorkflow: async () => ({ valid: true }), createWorkflowTemplate: async () => ({}),
    ...methods,
    saveWorkflowDraft: async (cid, body) => {
      requests.push({ cid, ...body });
      if (methods.saveWorkflowDraft) return methods.saveWorkflowDraft(cid, body);
      return { revision: body.revision + 1, graph: body.graph };
    },
  };
  for (const [method, fn] of Object.entries(mocks)) t.mock.method(api, method, fn);
  state.workspaceMode = 'workflow';
  return {
    requests, root, template, agent, removed, badge, dialog, fields, toastBox,
    cancel: () => cancel.onclick(),
    submit: () => fields['#wfs-form'].onsubmit({ preventDefault() {} }),
    mergeAgent: value => listeners['#wfi-merge-agent']({currentTarget:{value}}),
    execution: mode => execution.find(b => b.dataset.wfiExecution === mode).onclick(),
    addAnother: () => listeners['#wfi-add-chat-seat'](),
    async select(cid) {
      state.activeChatId = cid;
      state.chatData = { chat: { id: cid }, participants: [], runs: [] };
      resetWorkflowForChat(cid);
      await tick();
    },
    edit(value) {
      node.ondblclick({ stopPropagation() {}, target: { closest: () => null } });
      listeners['#wfi-task']({ currentTarget: { value } });
    },
    click: button => listeners['#wf-btn-' + button](),
  };
}

test('one-off run sends the edited graph only on confirmation and retains edits after a retry', async t => {
  const starts = [];
  const run = { id: 42, status: 'completed', revision: 0, temporary: true, entries: [], nodes: {} };
  const ui = editor(t, {
    startWorkflowRun: async (cid, body) => {
      starts.push({ cid, ...body });
      if (starts.length === 1) throw new Error('network error');
      run.graph = body.graph;
      return run;
    },
    getWorkflowRun: async () => run,
  });
  await ui.select('one-off');
  ui.edit('only once');
  ui.click('start');
  await tick();
  assert.equal(ui.requests.length, 0);
  assert.match(ui.dialog.innerHTML, /仅本次运行/);
  ui.cancel();
  assert.equal(starts.length, 0);
  ui.click('start');
  await tick();
  await ui.submit();
  assert.match(ui.fields['#wfs-submit'].textContent, /仅本次运行/);
  await ui.submit();
  assert.equal(starts.length, 2);
  assert.equal(starts[0].request_id, starts[1].request_id);
  assert.equal(starts[1].revision, 3);
  assert.equal(starts[1].graph.nodes[0].task, 'only once');
  assert.equal(ui.requests.length, 0);
  assert.doesNotMatch(ui.root.innerHTML, /运行 v0/);
  await ui.select('other');
  await ui.select('one-off');
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.nodes[0].task, 'only once');
});

test('saved runs use their revision and edits made during confirmation invalidate the request', async t => {
  const starts = [];
  const ui = editor(t, { startWorkflowRun: async (_cid, body) => { starts.push(body); throw new Error('network error'); } });
  await ui.select('saved-run');
  ui.click('start');
  await tick();
  await ui.submit();
  assert.equal(starts[0].revision, 3);
  assert.ok(!Object.hasOwn(starts[0], 'graph'));
  ui.edit('first');
  ui.click('start');
  await tick();
  ui.edit('second');
  await ui.submit();
  assert.match(ui.fields['#wfs-err'].textContent, /已变化/);
  assert.equal(starts.length, 1);
  assert.equal(ui.requests.length, 0);
});

test('first one-off run has no saved version and setting a default does not replace the paused run', async t => {
  const actions = [], starts = [];
  let run;
  const ui = editor(t, {
    getWorkflowDraft: async () => sample('first', 0),
    listWorkflowRuns: async () => ({runs: run ? [run] : []}),
    startWorkflowRun: async (cid, body) => {
      starts.push(body);
      run = {id: 15, workflow_id: 7, revision: 0, temporary: true, status: 'waiting_human',
        wait_reason: {code:'user_pause', label:'已暂停'}, current_entry_id: 5, graph: body.graph,
        nodes: {work: {id:'work',mode:'single',agents:['gpt']}},
        entries: [{id:5,node_id:'work',members:['gpt'],status:'waiting_human'}]};
      return run;
    },
    getWorkflowRun: async () => run,
    workflowRunAction: async (_cid, _wid, body) => { actions.push(body); return run; },
  });
  await ui.select('first-run');
  ui.edit('temporary');
  ui.click('start');
  await tick();
  await ui.submit();
  assert.equal(starts[0].revision, 0);
  assert.equal(starts[0].graph.nodes[0].task, 'temporary');
  assert.equal(ui.requests.length, 0);
  assert.match(ui.root.innerHTML, /仅本次运行/);
  assert.doesNotMatch(ui.root.innerHTML, /运行 v0/);
  await ui.select('other');
  await ui.select('first-run');
  ui.edit('future default');
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.nodes[0].task, 'future default');
  assert.equal(actions.length, 0);
  ui.click('apply');
  await tick();
  assert.equal(actions[0].action, 'apply_draft');
  assert.equal(actions[0].run_revision, 0);
  assert.equal(actions[0].revision, 1);
});

test('已移出的工作树失败只作历史记录，当前两席完成后提示合并', async t => {
  const members = ['gpt','gemini'];
  const run = {id:5,current_entry_id:40,revision:4,status:'waiting_human',graph:sample('并行').graph,
    nodes:{work:{id:'work',name:'并行',mode:'worktree',agents:members}},
    entries:[{id:40,node_id:'work',status:'waiting_human',members,base_commit:'abc',
      tasks:[{id:1,participant_id:'workbuddy',status:'failed'}, {id:2,participant_id:'gpt',status:'interrupted'},
        {id:3,participant_id:'gemini',status:'succeeded'}, {id:4,participant_id:'gpt',status:'succeeded'}]}]};
  const ui = editor(t, {listWorkflowRuns:async () => ({runs:[run]}),getWorkflowRun:async () => run});
  await ui.select('A');
  assert.match(ui.root.innerHTML, /@workbuddy[\s\S]*已移出本块/);
  assert.match(ui.root.innerHTML, /合并并继续/);
  assert.doesNotMatch(ui.root.innerHTML, /仅重试未成功席位/);
});

test('暂停后在工作块里切换接力，提示本轮保留原有工作树', async t => {
  const {selectWorkflowDraft, renderWorkflowWorkspace} = require('../web/js/workflow_canvas.js');
  const draft = sample('整理文稿');
  const members = ['gemini','gpt'];
  Object.assign(draft.graph.nodes[0], {mode:'worktree',agents:members});
  const run = {id:7,current_entry_id:40,revision:3,status:'waiting_human',graph:structuredClone(draft.graph),
    nodes:{work:structuredClone(draft.graph.nodes[0])},entries:[
      {id:40,node_id:'work',status:'waiting_human',members,base_commit:'abc',tasks:[]}]};
  const ui = editor(t, {getWorkflowDraft:async () => draft, listWorkflowRuns:async () => ({runs:[run]}),getWorkflowRun:async () => run});
  await ui.select('edit-paused');
  selectWorkflowDraft('work');
  renderWorkflowWorkspace();
  ui.execution('single');
  assert.match(ui.root.innerHTML, /当前块已创建并行工作树.*新运行/);
  assert.equal(run.nodes.work.mode, 'worktree');
  assert.equal(ui.requests.length, 0);
});

test('合并 Agent 默认跟随本块首席，可指定本块其他席位，移除后回到默认', async t => {
  const draft = sample('并行');
  Object.assign(draft.graph.nodes[0], {mode:'worktree', agents:['gemini','gpt','workbuddy']});
  const ui = editor(t, {getWorkflowDraft:async () => draft});
  await ui.select('merge-seats');
  state.chatData.participants = ['gpt','extra','gemini','workbuddy'].map(id => ({id}));
  ui.edit('并行');
  const picker = ui.root.innerHTML.match(/id="wfi-merge-agent"[^>]*>([\s\S]*?)<\/select>/)[1];
  assert.match(picker, /本块第一席 · @gemini/);
  assert.match(picker, /value="workbuddy"/);
  assert.doesNotMatch(picker, /@extra/);
  ui.mergeAgent('workbuddy');
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.nodes[0].merge_agent,'workbuddy');
  state.chatData.participants.pop();
  ui.removed.onclick();
  ui.click('save');
  await tick();
  assert.equal(ui.requests[1].graph.nodes[0].merge_agent,undefined);
});

test('合并席位只随席位配置一起保存，画布能清除步骤库的指定合并人', async t => {
  const {buildModulePayloadFromNode, toggleModuleSeat} = require('../web/js/workflow_canvas.js');
  const draft = sample('并行');
  draft.graph.nodes[0].module = 'build';
  const mod = {id:'build', mode:'worktree', agents:['a','b','c'], merge_agent:'b'};
  const ui = editor(t, {getWorkflowDraft:async () => draft, listWorkflowModules:async () => ({modules:[mod]})});
  await ui.select('merge-module');
  state.chatData.participants = mod.agents.map(id => ({id}));
  ui.edit('并行');
  assert.match(ui.root.innerHTML, /id="wfi-merge-agent"[\s\S]*?value="b" selected/);
  ui.mergeAgent('');
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.nodes[0].merge_agent,null);
  assert.equal(buildModulePayloadFromNode(mod,null,'并行').merge_agent,undefined);
  const saved = buildModulePayloadFromNode(mod,null,'并行',{includeSeats:true});
  assert.equal(saved.merge_agent,'b');
  toggleModuleSeat(saved,'b');
  assert.equal(saved.merge_agent,undefined);
});

test('快照冲突只允许确认后选整棵树，网络重试沿用决定编号，过期选择不可重放', async t => {
  const review = {state:'decision', agent:'gpt', base:'a'.repeat(40), current:'b'.repeat(40), kind:'external',
    left:'b'.repeat(40), right:'c'.repeat(40), left_label:'主目录', right_label:'并行实现',
    left_branch:'merge/main', right_branch:'merge/result', key:'review-99', explanation:'冲突 <script>',
    conflicts:['src/a&b.js'], files:['src/b.js']};
  const entry = {id:40,node_id:'work',status:'waiting_human',members:['gpt','gemini'],merge_review:review,merge_worktree:'staging'};
  const run = {id:5,current_entry_id:40,revision:1,status:'waiting_human',graph:sample('并行').graph,
    nodes:{work:{id:'work',mode:'worktree',agents:entry.members}}, entries:[entry]};
  const actions = [];
  const ui = editor(t, {listWorkflowRuns:async () => ({runs:[run]}), getWorkflowRun:async () => run,
    workflowRunAction:async (cid, wid, body) => {
      actions.push({cid,wid,...body});
      if (actions.length === 1) throw new Error('连接中断');
      run.status = entry.status = 'completed';
      entry.merge_commit = review.right;
      entry.merge_review = {...review, state:'published',choice:'right'};
      return run;
    }});
  await ui.select('merge-test');
  assert.match(ui.root.innerHTML, /data-wf-merge-review/);
  assert.match(ui.root.innerHTML, /初始[\s\S]*?#aaaaaaaaaa[\s\S]*?主目录[\s\S]*?#bbbbbbbbbb/);
  assert.doesNotMatch(ui.root.innerHTML, /wf-act-merge-only|wf-act-retry|data-wf-select=|data-wf-play=|id="wf-btn-apply"/);
  for (const action of ['resume','retry','restart','select','merge_only','apply_draft']) {
    await submitWorkflowAction({action}, {id:5,current_entry_id:40});
  }
  const button = {dataset:{flowId:'5',flowEntry:'40',wfMergeReview:review.key}};
  openWorkflowMergeReview(button);
  for (const value of [review.base,review.left,review.right,'merge/main','merge/result','冲突 &lt;script&gt;',
    'src/a&amp;b.js','src/b.js','主目录','并行实现','重新设计','覆盖']) assert.ok(ui.dialog.innerHTML.includes(value), value);
  assert.doesNotMatch(ui.dialog.innerHTML, /<script>/);
  assert.match(ui.dialog.innerHTML, /id="wf-merge-confirm"[^>]*disabled/);
  const form = ui.fields['#wf-merge-form'];
  const submit = () => form.onsubmit({preventDefault() {}});
  await submit();
  assert.equal(actions.length,0);
  form.onchange({target:{value:'right'}});
  await submit();
  assert.match(ui.fields['#wf-merge-error'].textContent,/连接中断/);
  await submit();
  assert.equal(actions.length,2);
  assert.ok(actions[0].request_id);
  assert.deepEqual(actions[0], {cid:'merge-test',wid:5,entry_id:40,action:'resolve_merge',key:review.key,
    choice:'right',request_id:actions[0].request_id});
  assert.deepEqual(actions[0],actions[1]);
  assert.match(ui.root.innerHTML, /#cccccccccc/);
  await submit();
  assert.equal(actions.length,2);
  openWorkflowMergeReview(button);
  assert.doesNotMatch(ui.dialog.innerHTML, /wf-merge-confirm/);
});

function mergeHistory(t, status, review, handle) {
  const entry = {id:44,node_id:'work',status,merge_review:review};
  const run = {id:7,current_entry_id:44,status,graph:sample('并行').graph,
    nodes:{work:{id:'work',mode:'worktree',agents:['a','qa']}},entries:[entry]};
  const actions = [];
  const ui = editor(t, {listWorkflowRuns:async () => ({runs:[run]}),getWorkflowRun:async () => run,
    workflowRunAction:async (_cid,_wid,body) => {
      actions.push(body);
      handle?.(entry);
      return run;
    }});
  return {ui, actions, entry, run, open:() => openWorkflowMergeReview({dataset:{flowId:'7',flowEntry:'44'}})};
}

test('合并倒计时按服务器剩余时间显示，到期只刷新一次，不代替服务端选边', async t => {
  t.mock.timers.enable({apis:['Date','setTimeout'],now:500000});
  const review = {state:'decision',agent:'qa',kind:'external',key:'k',base:'base',left:'left',right:'right',
    server_ms:20000,deadline_ms:50000,auto_choice:'right',right_label:'并行实现'};
  const {ui,actions,open} = mergeHistory(t,'waiting_human',review);
  const counter = {dataset:{wfCountdown:'k'}};
  global.document.querySelectorAll = () => [counter];
  await ui.select('clock');
  open();
  assert.match(ui.dialog.innerHTML,/30 秒后自动采用「并行实现」/);
  assert.match(ui.dialog.innerHTML,/停止倒计时/);
  t.mock.timers.tick(12000);
  assert.match(counter.textContent,/18 秒后/);
  await refreshWorkflowRun();
  assert.match(mergeCountdownHtml(review),/18 秒后/);
  const reads = api.getWorkflowRun.mock.callCount();
  t.mock.timers.tick(18000);
  t.mock.timers.tick(1000);
  await tick();
  assert.match(counter.textContent,/倒计时结束/);
  assert.equal(api.getWorkflowRun.mock.callCount(),reads+1);
  t.mock.timers.tick(30000);
  assert.equal(api.getWorkflowRun.mock.callCount(),reads+1);
  assert.equal(actions.length,0);
});

test('可手动停止合并倒计时并保留 Git 树选项', async t => {
  const review = {state:'decision',agent:'qa',kind:'external',key:'k',base:'base',left:'left',right:'right',
    deadline_ms:Date.now()+30000,auto_choice:'right'};
  const {ui,actions,open} = mergeHistory(t,'waiting_human',review, entry => {
    entry.merge_review = {...review,deadline_ms:null,hold_reason:'已手动暂停'};
  });
  await ui.select('hold');
  open();
  await ui.fields['#wf-merge-hold'].onclick();
  assert.equal(actions.length,1);
  assert.equal(actions[0].action,'hold_merge');
  assert.equal(actions[0].key,'k');
  assert.equal(actions[0].choice,undefined);
  assert.match(ui.dialog.innerHTML,/已手动暂停/);
  assert.match(ui.dialog.innerHTML,/name="tree" value="right"/);
  assert.doesNotMatch(ui.dialog.innerHTML,/停止倒计时/);
});

test('Git 树按初始、分支、写回排列，回退绑定历史步骤和当前步骤，过期或运行中均不派发', async t => {
  const review = {state:'published',agent:'qa',kind:'external',key:'k',base:'base',left:'left',right:'right',
    merged:'merged',can_restore:true,backup_branch:'saved',backup:'saved-oid',restored_from:15,
    source_tips:[{participant_id:'a',tip:'aabbccddeeff'}]};
  const {ui,actions,open,run} = mergeHistory(t,'completed',review);
  run.current_entry_id = 49;
  run.entries.push({id:49,node_id:'review',status:'completed'});
  await ui.select('restore');
  assert.match(ui.root.innerHTML,/Git 树与回退/);
  open();
  assert.match(ui.dialog.innerHTML,/从执行 #15 回退/);
  assert.match(ui.dialog.innerHTML,/初始快照[\s\S]*?#left[\s\S]*?#aabbccddee[\s\S]*?#right[\s\S]*?#merged/);
  assert.match(ui.dialog.innerHTML,/value="backup"/);
  const form = ui.fields['#wf-merge-form'];
  await form.onsubmit({preventDefault() {}});
  assert.equal(actions.length,0);
  form.onchange({target:{value:'left'}});
  await form.onsubmit({preventDefault() {}});
  assert.ok(actions[0].request_id);
  assert.deepEqual(actions[0],{action:'restore_merge',entry_id:44,current_entry_id:49,key:'k',choice:'left',request_id:actions[0].request_id});
  run.current_entry_id = 50;
  await form.onsubmit({preventDefault() {}});
  assert.equal(actions.length,1);
  assert.match(ui.fields['#wf-merge-error'].textContent,/运行状态已变化/);
  run.status = 'running';
  open();
  assert.doesNotMatch(ui.dialog.innerHTML,/name="tree"/);
  assert.match(ui.dialog.innerHTML,/暂停/);
});

test('已完成的普通并行块也可查看 Git 树，切换群后旧选择无效', async t => {
  const review = {state:'published',key:'k',base:'base',merged:'result',can_restore:true};
  const {ui,actions,open,run,entry} = mergeHistory(t,'completed',review);
  entry.tasks = [{participant_id:'a',tip:'aabbccddeeff',status:'succeeded'},{participant_id:'b',tip:'wrong',status:'failed'}];
  await ui.select('normal');
  state.workspaceMode = 'chat';
  assert.match(workflowPlaybackHtml(run),/Git 树与回退/);
  open();
  assert.match(ui.dialog.innerHTML,/value="redesign"[\s\S]*?#aabbccddee[\s\S]*?value="merged"/);
  assert.doesNotMatch(ui.dialog.innerHTML,/value="(left|right|backup)"|wrong/);
  const form = ui.fields['#wf-merge-form'];
  form.onchange({target:{value:'merged'}});
  await ui.select('different');
  await form.onsubmit({preventDefault() {}});
  assert.equal(actions.length,0);
});

test('主目录再次变化时保留说明，可重新核对，新一轮只接受新编号', async t => {
  const review = {state:'decision',agent:'qa',kind:'seats',key:'merge-1',base:'base',current:'current',left:'a',right:'b'};
  const entry = {id:44,node_id:'work',status:'waiting_human',members:['a','qa'],merge_review:review};
  const run = {id:7,current_entry_id:44,status:'waiting_human',graph:sample('并行').graph,
    nodes:{work:{id:'work',mode:'worktree',agents:entry.members}},entries:[entry]};
  const actions = [];
  const ui = editor(t, {listWorkflowRuns:async () => ({runs:[run]}),getWorkflowRun:async () => run,
    workflowRunAction:async (_cid,_wid,body) => {
      actions.push(body);
      if (body.choice === 'left') throw Object.assign(new Error('主目录已再次变化'),{status:409});
      entry.merge_review = {...review, key:'merge-2',kind:'external'};
      return run;
    }});
  await ui.select('merge-new');
  const button = {dataset:{flowId:'7',flowEntry:'44'}};
  openWorkflowMergeReview(button);
  assert.match(ui.dialog.innerHTML,/其余席位/);
  ui.cancel();
  assert.equal(actions.length,0);
  openWorkflowMergeReview(button);
  const form = ui.fields['#wf-merge-form'];
  const choose = value => {
    form.onchange({target:{value}});
    return form.onsubmit({preventDefault() {}});
  };
  await choose('left');
  assert.match(ui.fields['#wf-merge-error'].textContent,/主目录已再次变化/);
  await choose('recheck');
  assert.equal(actions[1].action,'recheck_merge');
  assert.equal(actions[1].key,'merge-1');
  assert.equal(actions[1].choice,undefined);
  await choose('redesign');
  assert.equal(actions.length,2);
  openWorkflowMergeReview(button);
  await choose('redesign');
  assert.equal(actions[2].key,'merge-2');
  assert.equal(actions[2].choice,'redesign');
  assert.notEqual(actions[2].request_id,actions[0].request_id);
});

test('合并核对暂停与 Agent 出错时，只提供恢复核对，不允许提前采用分支', async t => {
  const review = {state:'reviewing',agent:'qa',kind:'external',key:'merge-1',base:'base',current:'current',left:'a',right:'b'};
  const entry = {id:44,node_id:'work',status:'waiting_human',merge_worktree:'stage',merge_review:review};
  const run = {id:7,current_entry_id:44,status:'waiting_human',graph:sample('并行').graph,
    nodes:{work:{id:'work',mode:'worktree',agents:['a','qa']}},entries:[entry]};
  const ui = editor(t, {listWorkflowRuns:async () => ({runs:[run]}),getWorkflowRun:async () => run});
  await ui.select('merge-pause');
  assert.match(ui.root.innerHTML,/继续合并核对/);
  assert.doesNotMatch(ui.root.innerHTML,/wf-act-merge-only|wf-btn-apply|wf-act-retry/);
  const button = {dataset:{flowId:'7',flowEntry:'44'}};
  openWorkflowMergeReview(button);
  assert.doesNotMatch(ui.dialog.innerHTML, /name="tree"/);
  review.state = 'error';
  review.explanation = '连接中断';
  await refreshWorkflowRun();
  openWorkflowMergeReview(button);
  assert.match(ui.dialog.innerHTML,/连接中断/);
  assert.match(ui.dialog.innerHTML,/value="recheck"/);
  assert.doesNotMatch(ui.dialog.innerHTML,/value="(left|right|redesign)"/);
});

test('only the stopped step shows the cause, recovery action and escaped technical detail', async t => {
  const error = 'Codex thread/resume 失败 <session> already has an active writer';
  const run = { id: 5, current_entry_id: 40, revision: 2, status: 'waiting_human', error,
    graph: sample('讨论循环').graph, nodes: { work: { id: 'work', name: '讨论循环', mode: 'round_robin' } },
    entries: [{ id: 39, node_id: 'work', status: 'cancelled', error:'已按新草稿重新配置' },
      { id: 40, node_id: 'work', status: 'waiting_human', error, members: ['gemini', 'gpt'] }],
    wait_reason: { code: 'codex_busy', severity: 'error', label: 'Codex 会话被占用', message: '本轮尚未发送。',
      action: '释放后点继续。', detail: error, seat: 'gpt', task_id: 332, node_name: '讨论循环' } };
  const ui = editor(t, { listWorkflowRuns: async () => ({ runs: [run] }), getWorkflowRun: async () => run });
  await ui.select('A');
  assert.equal(ui.badge.textContent, 'Codex 会话被占用');
  assert.match(ui.badge.className, /\berr\b/);
  const html = ui.root.innerHTML;
  assert.match(html, /data-wf-play="resume"\s+data-flow-id="5" data-flow-entry="40"\s*>继续/);
  assert.match(html, /wf-card-top[\s\S]*?Codex 会话被占用[\s\S]*?wf-card-meta/);
  assert.match(html, /wf-run-dock-head[\s\S]*?Codex 会话被占用[\s\S]*?wf-human-box/);
  assert.match(html, /wf-entry-card is-current[\s\S]*?Codex 会话被占用[\s\S]*?<\/summary>/);
  assert.doesNotMatch(html.slice(html.lastIndexOf('wf-entry-card')), /Codex 会话被占用/);
  for (const text of ['@gpt', '#332', '本轮尚未发送。', '释放后点继续。', '&lt;session&gt;']) assert.ok(html.includes(text), text);
  assert.equal(html.match(/active writer/g)?.length, 1);
  assert.match(html, /已按新草稿重新配置/);
  assert.doesNotMatch(html, /<session>|等待人工处理|form-error/);
  run.wait_reason = {code:'round_limit', severity:'warning', label:'已达讨论上限', message:'已讨论 2 轮'};
  await refreshWorkflowRun();
  assert.equal(ui.badge.textContent, '已达讨论上限');
  assert.doesNotMatch(ui.root.innerHTML, /active writer|form-error|sync-badge err/);
  delete run.wait_reason;
  await refreshWorkflowRun();
  assert.match(ui.root.innerHTML, /等待人工处理[\s\S]*?active writer/);
  run.status = run.entries[1].status = 'running';
  run.error = run.entries[1].error = null;
  await refreshWorkflowRun();
  assert.equal(ui.badge.textContent, '运行中');
  assert.doesNotMatch(ui.root.innerHTML, /active writer|已达讨论上限|等待人工/);
});

test('while viewing history, resume targets the occupied live seat and never bypasses manual selection', async t => {
  const entry = {id:40, node_id:'work', status:'waiting_human', members:['gpt']};
  const live = {id:5, current_entry_id:40, status:'waiting_human', entries:[entry],
    wait_reason:{code:'codex_busy', severity:'error', label:'Codex 会话被占用'},
    graph: sample('讨论循环').graph, nodes:{work:{id:'work',mode:'round_robin'}}};
  const past = {id:4,status:'completed',graph:sample('历史运行').graph,entries:[]};
  const ui = editor(t, {
    listWorkflowRuns: async () => ({runs:[{id:live.id, status:live.status, current_entry_id:40}, past]}),
    getWorkflowRun: async (_,id) => id === 5 ? live : past,
  });
  await ui.select('A');
  await refreshWorkflowRun('A', 4);
  assert.match(ui.root.innerHTML, /历史运行/);
  assert.match(ui.root.innerHTML, /data-wf-play="resume"\s+data-flow-id="5" data-flow-entry="40"/);
  entry.route_state = 'awaiting_choice';
  live.wait_reason = {code:'route_choice', severity:'warning', label:'待选择去向'};
  await refreshWorkflowRun();
  assert.equal(ui.badge.textContent, '待选择去向');
  assert.doesNotMatch(ui.root.innerHTML, /data-wf-play="resume"/);
  entry.route_state = null;
  entry.members = [];
  live.wait_reason = {code:'missing_agent', severity:'warning', label:'缺少席位'};
  await refreshWorkflowRun('A', 5);
  assert.doesNotMatch(ui.root.innerHTML, /data-wf-play="resume"/);
  entry.resume_members = ['gpt'];
  live.wait_reason = {code:'no_reviewer', label:'审查待继续', action:'点「继续」按原配置审查。'};
  await refreshWorkflowRun('A', 5);
  assert.match(ui.root.innerHTML, /点「继续」按原配置审查/);
  assert.match(ui.root.innerHTML, /data-wf-play="resume"\s+data-flow-id="5" data-flow-entry="40"/);
  assert.doesNotMatch(ui.root.innerHTML, /无可用席位|席位已被排除/);
});

test('applying a saved draft targets the selected pause, refreshes the overview and never resumes', async t => {
  const actions = [];
  let run = { id: 8, workflow_id: 18, current_entry_id: 24, revision: 2, status: 'waiting_human',
    graph: sample('old').graph, nodes: { work: { id: 'work', mode: 'single', agents: ['gemini'] } },
    entries: [{ id: 24, node_id: 'work', status: 'waiting_human', members: ['gemini'] }] };
  const ui = editor(t, {
    listWorkflowRuns: async () => ({runs:[run]}), getWorkflowRun: async () => run,
    workflowRunAction: async (cid, wid, body) => {
      actions.push({cid, wid, ...body});
      run = {...run, revision:3, current_entry_id:25, graph:sample('new').graph,
        nodes:{work:{id:'work',mode:'single',agents:['gpt']}},
        entries:[...run.entries, {id:25,node_id:'work',members:['gpt'],status:'waiting_human'}]};
      return run;
    },
  });
  await ui.select('A');
  assert.match(ui.root.innerHTML, /id="wf-btn-apply"/);
  ui.click('apply');
  await tick();
  assert.equal(actions.length, 1);
  assert.deepEqual(actions[0], {cid:'A',wid:8,action:'apply_draft',entry_id:24,revision:3,run_revision:2,
    request_id:actions[0].request_id});
  assert.equal(codeWorkflowOverview().current_entry_id,25);
  assert.equal(codeWorkflowOverview().status,'waiting_human');
  assert.equal(ui.requests.length,0);
});

test('Codex joins as the legacy gpt agent and the new seat is immediately bound to the edited step', async t => {
  const ui = editor(t);
  const codex = { id:'gpt', name:'GPT', client_name:'Codex', source_kind:'cli', runner:'gpt', model:'astra' };
  state.agents = [codex, { id:'wb', name:'WorkBuddy', source_kind:'acp' }];
  await ui.select('A');
  let selected, bind;
  initWorkflowCanvas({ onOpenAddSeat: (agent, onJoined) => { selected = agent; bind = onJoined; } });
  ui.edit('keep my draft');
  assert.match(ui.root.innerHTML, /data-wfi-join-agent="gpt"[^>]*>[\s\S]*?Codex/);
  assert.match(ui.root.innerHTML, /data-wfi-join-agent="wb"/);
  ui.agent.onclick();
  assert.equal(selected, codex);
  state.chatData.participants.push({ id:'gpt', display_tag:'GPT', agent_id:'gpt' });
  bind('gpt');
  assert.doesNotMatch(ui.root.innerHTML, /data-wfi-join-agent="gpt"/);
  assert.match(ui.root.innerHTML, /data-wfi-toggle-seat="gpt"[^>]*aria-pressed="true"/);
  assert.match(ui.root.innerHTML, /Codex/);
  assert.match(ui.root.innerHTML, /astra/);
  ui.addAnother();
  state.chatData.participants.push({ id:'gpt-2', display_tag:'GPT', agent_id:'gpt', overrides:{model:'mini'} });
  bind('gpt-2');
  assert.match(ui.root.innerHTML, /@gpt-2/);
  assert.match(ui.root.innerHTML, /mini/);
  ui.click('save');
  await tick();
  const saved = ui.requests[0].graph.nodes[0];
  assert.equal(saved.task, 'keep my draft');
  assert.deepEqual(saved.agents, ['gpt','gpt-2']);
  assert.equal(saved.mode ?? 'single','single');
  assert.ok(ui.root.innerHTML.includes('顺序接力'));
  assert.ok(!ui.root.innerHTML.includes('wfi-merge-agent'));
});

test('多席写入块可在顺序接力和并行实现之间切换，重载保留顺序、分工和人工出口', async t => {
  let draft = sample('整理文稿');
  const agents = ['gemini','gpt','workbuddy'];
  const agent_overrides = {gpt:{task:'修改文稿'},workbuddy:{role_card:'核对格式'}};
  Object.assign(draft.graph.nodes[0], {mode:'worktree', agents, merge_agent:'gpt', agent_overrides,
    route_policy:'manual', outputs:['completed','branch'], pause_outputs:['branch'], output_labels:{branch:'待确认'}});
  const ui = editor(t, {
    getWorkflowDraft: async () => structuredClone(draft),
    saveWorkflowDraft: async (_, body) => (draft = {revision:body.revision+1, graph:body.graph}),
  });
  await ui.select('relay');
  state.chatData.participants = agents.map(id => ({id}));
  ui.edit('整理文稿');
  const active = mode => ui.root.innerHTML.includes(`data-wfi-execution="${mode}" aria-pressed="true"`);
  assert.ok(active('worktree'));
  ui.execution('single');
  assert.ok(active('single'));
  assert.ok(!ui.root.innerHTML.includes('wfi-merge-agent'));
  ui.click('save');
  await tick();
  const saved = draft.graph.nodes[0];
  assert.equal(saved.mode,'single');
  assert.equal(saved.merge_agent,undefined);
  assert.deepEqual(saved.agents,agents);
  assert.deepEqual(saved.agent_overrides,agent_overrides);
  assert.equal(saved.route_policy,'manual');
  assert.deepEqual(saved.pause_outputs,['branch']);
  await ui.select('other');
  await ui.select('relay');
  state.chatData.participants = agents.map(id => ({id}));
  ui.edit('整理文稿');
  assert.ok(active('single'));
  assert.ok(ui.root.innerHTML.includes('>顺序接力</span>'));
  assert.match(ui.root.innerHTML, /data-wfi-toggle-seat="workbuddy"[^>]*><span class="mono">3\./);
  ui.execution('worktree');
  assert.ok(active('worktree'));
  assert.ok(ui.root.innerHTML.includes('wfi-merge-agent'));
  ui.click('save');
  await tick();
  assert.equal(draft.graph.nodes[0].mode,'worktree');
  assert.deepEqual(draft.graph.nodes[0].agents,agents);
  assert.equal(draft.graph.nodes[0].route_policy,'manual');
});

test('应用未绑定席位的接力模块与保存可复用步骤时保留多席和分工', () => {
  const {applyWorkflowModule, buildModulePayloadFromNode, toggleModuleSeat} = require('../web/js/workflow_canvas.js');
  const graph = sample('实现').graph;
  const node = graph.nodes[0];
  Object.assign(node, {mode:'worktree', agents:['b','a'], agent_overrides:{a:{task:'复核'}}});
  const modules = new Map([['build',{mode:'single'}]]);
  applyWorkflowModule(graph,node,'build',modules,[{id:'a'},{id:'b'}]);
  const saved = buildModulePayloadFromNode(node,modules,'接力',{includeSeats:true});
  assert.equal(saved.mode,'single');
  assert.deepEqual(saved.agents,['b','a']);
  assert.deepEqual(saved.agent_overrides,{a:{task:'复核'}});
  toggleModuleSeat(saved,'c');
  assert.deepEqual(saved.agents,['b','a','c']);
});

test('切换只改选中的执行块，保留同一画布上其他块和步骤库的模式', async t => {
  const draft = sample('整理文稿');
  const agents = ['gemini','gpt'];
  const mod = {id:'build',mode:'worktree',agents,merge_agent:'gpt'};
  draft.graph.nodes[0].module = 'build';
  draft.graph.nodes.push({id:'write',mode:'worktree',agents}, {id:'check',mode:'review_panel',agents},
    {id:'talk',mode:'round_robin',agents}, {id:'one',mode:'single',agents:['gpt']});
  draft.graph.edges.push({id:'handoff',source:'work',outcome:'completed',target:'write'});
  const ui = editor(t, {getWorkflowDraft:async () => draft,listWorkflowModules:async () => ({modules:[mod]})});
  await ui.select('flow');
  ui.edit('整理文稿');
  ui.execution('single');
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.nodes[0].merge_agent,null);
  assert.deepEqual(ui.requests[0].graph.edges,draft.graph.edges);
  assert.equal(mod.merge_agent,'gpt');
  assert.deepEqual(ui.requests[0].graph.nodes.map(n => n.mode),
    ['single','worktree','review_panel','round_robin','single']);
});

test('仅有自定义出口的块提示缺少 completed，保留原出口和执行方式', async t => {
  const draft = sample('整理文稿');
  Object.assign(draft.graph.nodes[0], {mode:'single', agents:['gemini','gpt'], outputs:['accept','revise']});
  const ui = editor(t, {getWorkflowDraft:async () => draft});
  await ui.select('custom');
  ui.edit('整理文稿');
  ui.execution('worktree');
  assert.match(ui.toastBox.textContent,/整理文稿.*completed/);
  ui.click('save');
  await tick();
  const saved = ui.requests[0].graph.nodes[0];
  assert.equal(saved.mode, 'single');
  assert.deepEqual(saved.outputs,['accept','revise']);
});

test('离群席位仍可从并行块移除，清掉失效的选线人与分工，保留在群席位顺序', async t => {
  const draft = sample('整理文稿');
  Object.assign(draft.graph.nodes[0], {mode:'worktree', agents:['workbuddy','gpt','gemini'],
    route_policy:'reviewer', route_agent:'workbuddy', agent_overrides:{workbuddy:{task:'旧分工'}, gpt:{task:'保留'}}});
  const ui = editor(t,{getWorkflowDraft:async () => draft});
  await ui.select('docs');
  state.chatData.participants = [{id:'gemini'}, {id:'gpt'}];
  ui.edit('整理文稿');
  assert.match(ui.root.innerHTML, /data-wfi-remove-missing="workbuddy"[^>]*>[^<]*移除/);
  assert.match(ui.root.innerHTML, /已离群/);
  const staleClick = ui.removed.onclick;
  staleClick();
  staleClick();
  assert.doesNotMatch(ui.root.innerHTML, /data-wfi-remove-missing=|@workbuddy/);
  assert.match(ui.root.innerHTML, /data-wfi-toggle-seat="gpt"[^>]*><span class="mono">1\./);
  assert.match(ui.root.innerHTML, /data-wfi-toggle-seat="gemini"[^>]*><span class="mono">2\./);
  ui.click('save');
  await tick();
  const saved = ui.requests[0].graph.nodes[0];
  assert.deepEqual(saved.agents, ['gpt','gemini']);
  assert.equal(saved.mode,'worktree');
  assert.equal(saved.route_agent,null);
  assert.deepEqual(saved.agent_overrides,{gpt:{task:'保留'}});
});

test('移除模块继承的离群席位后回到单席，保留独立指定的在群选线人', async t => {
  const draft = sample('整理文稿');
  draft.graph.nodes[0].module = 'compose';
  const mod = {id:'compose', mode:'worktree', agents:['workbuddy','gpt'], route_agent:'gemini'};
  const ui = editor(t,{getWorkflowDraft:async () => draft, listWorkflowModules:async () => ({modules:[mod]})});
  await ui.select('docs');
  state.chatData.participants = [{id:'gemini'}, {id:'gpt'}];
  ui.edit('整理文稿');
  assert.match(ui.root.innerHTML, /data-wfi-remove-missing="workbuddy"/);
  ui.removed.onclick();
  ui.click('save');
  await tick();
  const saved = ui.requests[0].graph.nodes[0];
  assert.deepEqual(saved.agents, ['gpt']);
  assert.equal(saved.mode,'single');
  assert.equal(saved.route_agent,undefined);
  assert.deepEqual(mod.agents,['workbuddy','gpt']);
});

test('a late add-seat callback cannot bind the identically named node in a different chat', async t => {
  const ui = editor(t);
  let bind;
  initWorkflowCanvas({ onOpenAddSeat: (agent, onJoined) => { bind = onJoined; } });
  await ui.select('A');
  ui.edit('A task');
  ui.addAnother();
  await ui.select('B');
  ui.edit('B task');
  bind('gpt');
  ui.click('save');
  await tick();
  assert.deepEqual(ui.requests.at(-1).graph.nodes[0].agents ?? [], []);
});

test('switching chats keeps local edits separate from other chats and running snapshots', async t => {
  const live = { id: 6, status: 'running', entries: [], graph: sample('snapshot').graph };
  let running = false;
  const ui = editor(t, {
    listWorkflowRuns: async cid => ({ runs: running && cid === 'A' ? [live] : [] }),
    getWorkflowRun: async () => live,
  });
  await ui.select('A');
  ui.edit('first');
  await ui.select('B');
  ui.edit('second');
  running = true;
  await ui.select('A');
  assert.equal(codeWorkflowOverview().graph.name, 'snapshot');
  assert.equal(ui.requests.length, 0);
  ui.click('save');
  await tick();
  await ui.select('B');
  ui.click('save');
  await tick();
  assert.deepEqual(ui.requests.map(r => [r.cid, r.revision, r.graph.nodes[0].task]), [['A', 3, 'first'], ['B', 3, 'second']]);
  assert.equal(live.graph.nodes[0].task, 'initial');
});

test('a save arriving after a chat switch cannot replace the next chat', async t => {
  const first = Promise.withResolvers();
  const ui = editor(t, { saveWorkflowDraft: async (cid, body) => {
    if (cid === 'A') await first.promise;
    return { revision: 4, graph: body.graph };
  } });
  await ui.select('A');
  ui.edit('A only');
  ui.click('save');
  await ui.select('B');
  ui.edit('B only');
  first.resolve();
  await tick();
  ui.click('save');
  await tick();
  assert.equal(ui.requests[1].graph.nodes[0].task, 'B only');
  assert.equal(ui.requests[1].revision, 3);
});

test('editing while saving preserves newer input and uses the acknowledged revision', async t => {
  const ui = editor(t);
  await ui.select('A');
  ui.edit('saved');
  ui.click('save');
  ui.edit('later');
  await tick();
  ui.click('save');
  await tick();
  assert.deepEqual(ui.requests.map(r => [r.revision, r.graph.nodes[0].task]), [[3, 'saved'], [4, 'later']]);
});

test('new workflow never retries a conflicting write with a fetched revision', async t => {
  const ui = editor(t, { saveWorkflowDraft: async () => { throw Object.assign(new Error('conflict'), { status: 409 }); } });
  await ui.select('A');
  ui.click('new');
  await tick();
  assert.equal(ui.requests.length, 1);
  assert.ok(ui.root.innerHTML.includes('wf-btn-reload'));
});

test('a remote change and a failed reload keep the original draft and its revision', async t => {
  let latest = 3;
  const ui = editor(t, { getWorkflowDraft: async cid => {
    if (!latest) throw new Error('offline');
    return sample(cid, latest);
  } });
  await ui.select('A');
  ui.edit('preserve me');
  await ui.select('B');
  latest = 5;
  await ui.select('A');
  assert.ok(ui.root.innerHTML.includes('wf-btn-reload'));
  latest = null;
  await loadWorkflowForChat('A', { keepDraft: false });
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].revision, 3);
  assert.equal(ui.requests[0].graph.nodes[0].task, 'preserve me');
});

test('a delayed reload cannot discard edits made after clicking reload', async t => {
  const latest = Promise.withResolvers();
  const ui = editor(t, { getWorkflowDraft: async cid => cid === 'A' && loading ? latest.promise : sample(cid) });
  let loading = false;
  await ui.select('A');
  ui.edit('before');
  loading = true;
  const load = loadWorkflowForChat('A', { keepDraft: false });
  ui.edit('after');
  latest.resolve(sample('new', 5));
  await load;
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].revision, 3);
  assert.equal(ui.requests[0].graph.nodes[0].task, 'after');
});

test('a validation result for older input does not mark newer work as invalid', async t => {
  const check = Promise.withResolvers();
  const ui = editor(t, { validateWorkflow: () => check.promise });
  await ui.select('A');
  ui.edit('corrected');
  check.resolve({ valid: false, errors: [{ node_id: 'work', message: 'outdated-error' }] });
  await tick();
  assert.ok(!ui.root.innerHTML.includes('outdated-error'));
});

test('applying a template in the old chat cannot rename or replace a new draft', async t => {
  const applying = Promise.withResolvers();
  const ui = editor(t, {
    getWorkflowDraft: async cid => cid === 'A' ? { revision: 0, graph: {} } : sample(cid),
    listWorkflows: async () => ({ workflows: [{ id: 'starter', revision: 2, name: 'starter' }] }),
    applyWorkflowTemplate: () => applying.promise,
  });
  await ui.select('A');
  ui.template.onclick();
  await ui.select('B');
  ui.edit('second');
  applying.resolve(sample('started', 1));
  await tick();
  ui.click('save');
  await tick();
  assert.equal(ui.requests[0].graph.name, 'B');
  assert.equal(ui.requests[0].graph.nodes[0].task, 'second');
});

test('quick review is available as a draggable built-in step', async t => {
  const ui = editor(t, {
    listWorkflowModules: async () => ({ modules: [{ id: 'quick_review', name: '快速审查', builtin: true, mode: 'review_panel' }] }),
  });
  await ui.select('A');
  assert.ok(ui.root.innerHTML.includes('data-wf-drag-mod="quick_review"'));
  assert.ok(ui.root.innerHTML.includes('data-wf-add-mod="quick_review"'));
});
