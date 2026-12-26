'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state, toast } = require('../web/js/state.js');
const { api } = require('../web/js/api.js');
const { resetWorkflowForChat, loadWorkflowForChat, codeWorkflowOverview, initWorkflowCanvas, refreshWorkflowRun } = require('../web/js/workflow_canvas.js');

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
  const listeners = {};
  const root = {
    querySelectorAll: selector => ({ '[data-wf-node]': [node], '[data-wf-empty-apply]': [template], '[data-wfi-join-agent]': [agent] }[selector] || []),
    querySelector(selector) {
      if (selector === '#wf-inspector') return this;
      return ['#wfi-task', '#wf-btn-save', '#wf-btn-apply', '#wf-btn-start', '#wf-btn-new', '#wf-btn-reload', '#wfi-add-chat-seat'].includes(selector)
        ? { addEventListener: (_, handle) => { listeners[selector] = handle; } } : null;
    },
  };
  const toastBox = {}, badge = {}, backdrop = {}, cancel = {};
  const fields = { '#wfs-form': {}, '#wfs-err': {}, '#wfs-submit': {}, '#wfs-ref-mode': {}, '#wfs-input': { value: '' } };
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
    requests, root, template, agent, badge, dialog, fields,
    cancel: () => cancel.onclick(),
    submit: () => fields['#wfs-form'].onsubmit({ preventDefault() {} }),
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
  assert.equal(saved.mode,'worktree');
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
