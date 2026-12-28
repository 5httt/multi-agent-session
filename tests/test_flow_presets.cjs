const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');
const { bindRoundLimit, roundLimitField } = require('../web/js/round_limit.js');
const { agentLabel, seatIdentity } = require('../web/js/state.js');

// Execute the actual form and handlers with a small DOM seam; no browser or real chat writes.
const source = readFileSync(join(__dirname, '../web/js/inspector.js'), 'utf8');
const flowCode = source.slice(source.indexOf('function flowSummaryHtml('), source.indexOf('// ==================== TAB 3:'));
const plain = (value) => JSON.parse(JSON.stringify(value));

function form(steps = [], maxRounds = 7, flow = {steps:[]}) {
  const cfg = {
    mode: 'sequential', execution: 'serial', max_rounds: maxRounds, manual_approval: false,
    consensus_policy: 'no_block', round_timeout_sec: null, auto_scope: true,
    auto_takeover: true, allow_discussion_questions: true,
    order: ['claude', 'gpt'], writers: ['gemini', 'claude'], steps,
    assignments: { backend: 'gemini', review: 'gpt', frontend: 'gemini', synthesis: 'claude' },
    fallback_seats: { backend: ['claude', 'gemini'] }, skill_injections: [],
  };
  const fields = new Map();
  function element() {
    return { value: '', checked: false, hidden: false, dataset: {},
      classList: { toggle() {} }, addEventListener(name, fn) { this['on' + name] = fn; },
      checkValidity() { return Number.isInteger(+this.value) && +this.value >= 1 && +this.value <= 10; },
      querySelectorAll() { return []; } };
  }
  const body = {
    querySelector(id) {
      if (!fields.has(id)) fields.set(id, element());
      return fields.get(id);
    },
    querySelectorAll(selector) {
      if (selector === '[data-preset]') return buttons;
      if (selector === '.fl-writer-chk:checked') return cfg.writers.map(value => ({ value }));
      return [];
    },
  };
  const buttons = ['parallel_gate', 'classic', 'worktree'].map(preset => ({ ...element(), dataset: { preset } }));
  for (const [id, value] of Object.entries({
    'fl-mode': cfg.mode, 'fl-exec': cfg.execution, 'fl-rounds': String(maxRounds ?? 3), 'fl-round-timeout': '',
    'fl-consensus': 'no_block', 'fl-be': 'gemini', 'fl-rev': 'gpt', 'fl-fe': 'gemini', 'fl-synth': 'claude',
  })) body.querySelector('#' + id).value = value;
  body.querySelector('#fl-rounds-unlimited').checked = maxRounds === null;
  for (const id of ['fl-auto-scope', 'fl-auto-takeover', 'fl-allow-questions']) body.querySelector('#' + id).checked = true;
  const calls = [], notices = [];
  let renders = 0;
  const context = vm.createContext({
    state: { activeChatId: 'chat-A', chatData: { chat: {}, participants: ['gemini', 'claude', 'gpt'].map(id => ({ id, display_tag: id })) }, discussion: cfg },
    api: { async patchDiscussion(cid, patch) { calls.push({ cid, patch: plain(patch) }); },
      async saveChatDefaults(cid) { calls.push({ defaultFrom: cid }); } },
    hooks: { async onRefreshChat() {}, onOpenSkills() {} },
    renderInspector() { renders++; }, toast: message => notices.push(message), bindRoundLimit, roundLimitField,
    escapeHtml: value => String(value), getParticipantById: id => ({id,display_tag:id}), seatIdentity,
    ROLES: {}, FALLBACK_STAGE_LABELS: { discussion: '讨论', backend: '后端', review: '审查', frontend: '前端' },
  });
  vm.runInContext(flowCode, context);
  context.renderFlowTab(body, flow);
  return { body, cfg, calls, notices, renders: () => renders,
    click: name => buttons.find(b => b.dataset.preset === name).onclick(),
    save: (id = 'fl-save') => body.querySelector('#flow-form').onsubmit({ preventDefault() {}, submitter: { id } }),
  };
}

test('配置页不提供画布执行方式开关，避免误改其他工作块', () => {
  const steps = ['worktree','single'].map((mode,i) => ({
    id:'part' + i, name:'步骤' + i, mode, policy:'reviewer', routes:1, agents:['gemini','gpt'],
  }));
  const f = form([], 7, {steps, editSerial:8, name:'文稿'});
  assert.doesNotMatch(f.body.innerHTML, /data-flow-mode|工作流执行模式|fl-exec/);
  assert.match(f.body.innerHTML, /data-edit-flow="part0"/);
});

test('画布接管后只提交群协作设置，不回写基础模式、角色和顺序', async () => {
  const f = form([], 7, {revision:3, name:'答辩', steps:[{id:'a',name:'审定',label:'由我选择',policy:'manual'}]});
  assert.match(f.body.innerHTML, /答辩[\s\S]*审定[\s\S]*由我选择/);
  assert.doesNotMatch(f.body.innerHTML, /快速选择协作模式|fl-rev|fl-exec|fl-manual|fl-default/);
  await f.save();
  assert.deepEqual(Object.keys(f.calls[0].patch).sort(), ['auto_takeover','fallback_seats']);
});

test('saving new-chat defaults includes pending form edits and uses the saved chat', async () => {
  const f = form();
  f.body.querySelector('#fl-fe').value = 'gpt';
  await f.save('fl-default');
  assert.equal(f.calls[0].patch.assignments.frontend, 'gpt');
  assert.deepEqual(f.calls[1], { defaultFrom: 'chat-A' });
  assert.match(f.notices.at(-1), /新群默认/);
  const ordinary = form();
  await ordinary.save();
  assert.equal(ordinary.calls.length, 1);
});

test('creating a chat preserves saved seats and roles unless the user edits the selection', async () => {
  const app = readFileSync(join(__dirname, '../web/js/app.js'), 'utf8');
  const code = app.slice(app.indexOf('async function openNewChatModal('), app.indexOf('// ==================== DATA REFRESH'));
  const members = ['gpt', 'gemini', 'workbuddy'].map((value) => ({
    value, checked: value === 'gpt', defaultChecked: value === 'gpt',
  }));
  const fields = new Map();
  const dialog = {
    querySelector(id) {
      if (id === '#cm-reset') return null;
      if (!fields.has(id)) fields.set(id, { value: '' });
      return fields.get(id);
    },
    querySelectorAll: (selector) => selector === '[name="cm-agent"]' ? members : [],
  };
  let html = '';
  const requests = [];
  const context = vm.createContext({
    state: { projects: [], agents: members.map(({ value }) => ({ id: value, name: value })) },
    api: { async getChatDefaults() {
      return { participants: [{ agent_id: 'gpt', display_tag: '实现者' }, { agent_id: 'gpt', display_tag: '审查者' }] };
    }, async createChat(pid, title, options) { requests.push(plain(options)); return { id: 'c' }; } },
    openModal(content, bind) { html = content; bind(dialog); },
    escapeHtml: String, agentLabel, closeModal() {}, async refreshProjectsList() {}, async selectProject() {}, draftEl: { focus() {} },
  });
  vm.runInContext(code, context);
  await context.openNewChatModal('p');
  assert.match(html, /实现者、审查者/);
  const submit = () => dialog.querySelector('#chat-form').onsubmit({ preventDefault() {} });
  await submit();
  dialog.querySelector('#cm-mode').value = 'parallel';
  await submit();
  members[2].checked = true;
  await submit();
  assert.deepEqual(requests, [{}, { discussion: { mode: 'parallel', manual_approval: true } },
    { agent_ids: ['gpt', 'workbuddy'], discussion: { mode: 'parallel', manual_approval: true } }]);
});

test('preset switching preserves unsaved fields and does not save or rebuild the form', async () => {
  const f = form();
  f.body.querySelector('#fl-fe').value = 'gpt';
  for (const [name, mode, manual, execution] of [
    ['parallel_gate', 'parallel', true, 'serial'], ['worktree', 'parallel', true, 'worktree'],
    ['classic', 'sequential', false, 'serial'],
  ]) {
    await f.click(name);
    assert.equal(f.calls.length, 0, 'preset must leave all changes in the form until Save');
    assert.equal(f.renders(), 0);
    assert.equal(f.body.querySelector('#fl-mode').value, mode);
    assert.equal(f.body.querySelector('#fl-manual').checked, manual);
    assert.equal(f.body.querySelector('#fl-exec').value, execution);
    assert.equal(f.body.querySelector('#fl-rounds').value, '7');
    assert.equal(f.body.querySelector('#fl-fe').value, 'gpt');
  }
  await f.save();
  const patch = f.calls[0].patch;
  assert.equal(f.calls.length, 1);
  assert.equal(patch.assignments.frontend, 'gpt');
  assert.equal(patch.assignments.backend, 'gemini');
  assert.equal(patch.max_rounds, 7);
  assert.equal(patch.consensus_policy, 'no_block');
  assert.equal(patch.round_timeout_sec, null);
  assert.deepEqual(patch.order, ['claude', 'gpt']);
  assert.deepEqual(patch.writers, ['gemini', 'claude']);
  assert.deepEqual(patch.fallback_seats.backend, ['claude', 'gemini']);
  assert.equal(patch.auto_takeover, true);
  assert.equal(patch.auto_scope, true);
});

test('switching to Worktree saves the chosen writers rather than the first two seats', async () => {
  const f = form();
  await f.click('worktree');
  await f.save();
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].patch.execution, 'worktree');
  assert.deepEqual(f.calls[0].patch.writers, ['gemini', 'claude']);
  assert.deepEqual(f.calls[0].patch.assignments, f.cfg.assignments);
});

test('unlimited rounds survive preset changes and reopening, and can be switched back to finite', async () => {
  const f = form();
  const input = f.body.querySelector('#fl-rounds');
  const toggle = f.body.querySelector('#fl-rounds-unlimited');
  input.value = '8';
  toggle.checked = true;
  toggle.onchange();
  assert.equal(input.disabled, true);
  await f.click('worktree');
  await f.save();
  assert.equal(f.calls[0].patch.max_rounds, null);
  toggle.checked = false;
  toggle.onchange();
  assert.equal(input.disabled, false);
  assert.equal(input.value, '8');
  const opened = form([], null);
  assert.match(opened.body.innerHTML, /id="fl-rounds-unlimited"[^>]*checked/);
  const reopenedToggle = opened.body.querySelector('#fl-rounds-unlimited');
  reopenedToggle.checked = false;
  reopenedToggle.onchange();
  opened.body.querySelector('#fl-rounds').value = '2';
  await opened.save();
  assert.equal(opened.calls[0].patch.max_rounds, 2);
});

test('canvas keeps unlimited rounds when inheriting a module, switching modes and saving a reusable step', async () => {
  const { syncNodeModeAndEdges, buildModulePayloadFromNode } = await import('../web/js/workflow_canvas.js');
  const modules = new Map([['talk', { mode: 'round_robin', max_rounds: null }]]);
  const node = { id: 'n', module: 'talk' };
  assert.equal(buildModulePayloadFromNode(node, modules, '复用讨论').max_rounds, null);
  syncNodeModeAndEdges(null, node, 'single', modules);
  syncNodeModeAndEdges(null, node, 'round_robin', modules);
  assert.equal(node.max_rounds, null);
  node.max_rounds = 4;
  assert.equal(buildModulePayloadFromNode(node, modules, '定长讨论').max_rounds, 4);
});

test('round toggle edits the saved node while the freshly opened canvas is still validating', async () => {
  const src = readFileSync(join(__dirname, '../web/js/workflow_canvas.js'), 'utf8');
  const load = src.slice(src.indexOf('export async function loadWorkflowForChat'),
    src.indexOf('export async function refreshWorkflowRun')).replace('export ', '');
  for (const remoteRevision of [3, 4, 5]) {
    const graph = { nodes: [{ id: 'talk', max_rounds: 3 }] };
    const wf = { loadSerial: 0, draftRevision: 4, draftGraph: structuredClone(graph), dirty: false };
    let edited = wf.draftGraph.nodes[0];
    const context = vm.createContext({
      wf, hooks: { onOverviewChanged() {} }, state: { activeChatId: 'chat-A', workspaceMode: 'workflow' },
      api: { async listWorkflowModules() { return {}; }, async listWorkflows() { return {}; },
        async listWorkflowRuns() { return {}; }, async getWorkflowDraft() { return { revision: remoteRevision, graph }; } },
      normalizeGraph: structuredClone, updateWorkflowModeBadge() {},
      renderWorkflowWorkspace() { edited = wf.draftGraph.nodes[0]; },
      async validateDraft() { edited.max_rounds = null; },
    });
    vm.runInContext(load, context);
    await context.loadWorkflowForChat('chat-A', { keepDraft: true });
    assert.equal(wf.draftGraph.nodes[0].max_rounds, null);
    assert.equal(wf.draftRevision, Math.max(4, remoteRevision));
  }
});

test('custom stages survive mode round trips and cannot be silently discarded by Save', async () => {
  const steps = [{ role: 'backend', seat: 'gemini', instruction: '保留接口约定', scopes: ['backend'] }];
  const f = form(steps);
  await f.click('worktree');
  await f.save();
  assert.equal(f.calls.length, 0);
  assert.match(f.notices.at(-1), /自定义.*串行|串行.*阶段/);
  await f.click('classic');
  await f.save();
  assert.equal(f.calls.length, 1);
  assert.deepEqual(f.calls[0].patch.steps, steps);
});

test('switching a node mode and saving a step keep assignments independent from native permissions', async () => {
  const { syncNodeModeAndEdges, buildModulePayloadFromNode } = await import('../web/js/workflow_canvas.js');
  const modules = new Map();
  const node = { id: 'work', mode: 'single', agents: ['gpt'], agent_overrides: { gpt: { task: '核对接口' } } };
  for (const mode of ['review_panel', 'round_robin', 'worktree', 'single']) {
    syncNodeModeAndEdges(null, node, mode, modules);
    const saved = buildModulePayloadFromNode(node, modules, '复用分工', true);
    assert.equal(node.permissions, undefined);
    assert.equal(saved.permissions, undefined);
    assert.equal(node.agent_overrides.gpt.task, '核对接口');
  }
});
