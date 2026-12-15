'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state, toast } = require('../web/js/state.js');
const { api } = require('../web/js/api.js');
const { resetWorkflowForChat, loadWorkflowForChat, codeWorkflowOverview, initWorkflowCanvas } = require('../web/js/workflow_canvas.js');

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
      return ['#wfi-task', '#wf-btn-save', '#wf-btn-new', '#wf-btn-reload', '#wfi-add-chat-seat'].includes(selector)
        ? { addEventListener: (_, handle) => { listeners[selector] = handle; } } : null;
    },
  };
  const toastBox = {};
  global.document = {
    getElementById: id => id === 'workflow-workspace' ? root : id === 'toast' ? toastBox : null,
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
    requests, root, template, agent,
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
