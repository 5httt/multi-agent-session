const { test } = require('node:test');
const assert = require('node:assert/strict');
const { nativeApprovalHtml, summarizeToolEvents, nativePermissionLabel, hasNativePermissions, state } = require('../web/js/state.js');
const { terminalPreview } = require('../web/js/native_permissions.js');

test('member, code and canvas share terminal permissions for supported adapters only', t => {
  const {agents, chatData} = state;
  t.after(() => Object.assign(state, {agents, chatData}));
  state.chatData = {participants:[{id:'writer', agent_id:'base', project_agent_id:'project'}]};
  const agent = {id:'project', source_kind:'custom_cli', source_config:{}};
  state.agents = [{id:'base',source_kind:'cli'}, agent];
  for (const adapter of ['pi','opencode','aider','qwen','text','json','dsh']) {
    agent.source_config.adapter = adapter;
    const supported = !['text','json','dsh'].includes(adapter);
    assert.equal(hasNativePermissions('writer'), supported, adapter);
    assert.equal(nativePermissionLabel(agent), supported ? '权限与命令' : '');
  }
  assert.equal(hasNativePermissions('unknown'), false);
  for (const source_kind of ['cli','local_profile','acp']) {
    assert.equal(nativePermissionLabel({source_kind}), '原生权限');
  }
  assert.equal(nativePermissionLabel({source_kind:'api',source_config:{borrow_runner:true}}), '原生权限');
});

test('terminal preview combines pending changes with the actual overrides on this seat', () => {
  const data = {modes:{'read-only':'只读',edit:'编辑'}, controls:[
    {key:'agent',label:'执行角色',choices:{plan:'规划',build:'实现'}},
  ], seat:{agent:'plan'}, project:{mode:'read-only',agent:'build'}};
  assert.match(terminalPreview(data, 'project', {mode:'edit',agent:'build'}), /编辑.*规划.*席位.*优先/);
  assert.match(terminalPreview(data, 'seat', {mode:'',agent:''}), /只读.*实现/);
  assert.match(terminalPreview(data, 'seat', {mode:'edit',agent:'plan'}), /编辑.*规划/);
  assert.match(terminalPreview({...data, project:{}}, 'seat', {mode:'',agent:''}), /原生客户端/);
});

test('Fast is offered only for native Codex and Claude Code and can inherit independently of permissions', () => {
  for (const runner of ['gpt','claude']) {
    for (const source_kind of ['cli','local_profile']) {
      assert.match(nativePermissionLabel({source_kind, runner}), /Fast/);
      assert.doesNotMatch(nativePermissionLabel({source_kind, runner:'gemini'}), /Fast/);
    }
    assert.doesNotMatch(nativePermissionLabel({source_kind:'api', runner, source_config:{borrow_runner:runner}}), /Fast/);
    assert.doesNotMatch(nativePermissionLabel({source_kind:'api', runner}), /Fast/);
    assert.doesNotMatch(nativePermissionLabel({source_kind:'acp', runner}), /Fast/);
  }
  const data = {client:'codex', modes:{'workspace-write':'工作区可写'}, approvals:{'on-request':'按需询问'},
    reviewers:{user:'由我审批'}, controls:[{key:'service_tier',label:'速度',choices:{fast:'Fast',standard:'标准'}}],
    seat:{service_tier:'standard'}, project:{mode:'workspace-write',approval:'on-request',reviewer:'user',service_tier:'fast'}};
  assert.match(terminalPreview(data, 'seat', {service_tier:''}), /请求.*工作区可写.*按需询问.*由我审批.*Fast/);
  assert.match(terminalPreview(data, 'project', data.project), /标准.*单独设置优先/);
  assert.doesNotMatch(terminalPreview(data, 'project', data.project), /Fast/);
  assert.match(terminalPreview({...data, client:'claude'}, 'seat', {service_tier:'fast'}), /请求.*Fast/);
});

const tool = 'mcp__workbenchskills__browse_skill';
const question = {
  id: 1480, actor: 'gemini', event_type: 'native_approval',
  text: '原生客户端请求确认 · Antigravity · ' + tool + '\n1. Allow\n2. Deny\n回复 /回答 #1480 选项编号',
};

test('native options are only actionable for the live unanswered request', () => {
  const live = { ...question, native_approval: { detail: 'Antigravity · ' + tool, options: ['Allow <once>', 'Deny'] } };
  const html = nativeApprovalHtml(live, null, 'running');
  assert.match(html, /data-native-choice="1"/);
  assert.match(html, /data-native-choice="2"/);
  assert.match(html, /Allow &lt;once&gt;/);
  assert.doesNotMatch(html, /回复 \/回答/);
  for (const [event, answer, status] of [
    [question, null, 'interrupted'],
    [{ ...question, native_approval: null }, null, 'running'],
    [live, null, 'interrupted'],
    [live, {text: '2'}, 'running'],
  ]) {
    const view = nativeApprovalHtml(event, answer, status);
    assert.doesNotMatch(view, /data-native-choice|回复 \/回答/);
    assert.match(view, answer ? /已选择.*2/ : /已失效/);
  }
});

test('the running older backend can use its existing numbered choices without a restart', () => {
  const html = nativeApprovalHtml(question, null, 'running');
  assert.match(html, /data-native-choice="1"/);
  assert.match(html, /data-native-choice="2"/);
  const irregular = { ...question, text: question.text.replace('2. Deny', '3. Deny') };
  assert.doesNotMatch(nativeApprovalHtml(irregular, null, 'running'), /data-native-choice/);
  assert.match(nativeApprovalHtml(irregular, null, 'running'), /回复 \/回答/);
});

test('tool start, progress and pending are status updates, not completed executions', () => {
  const summary = summarizeToolEvents(['started', 'in_progress', 'pending'].map(status => ({text: tool + ' · ' + status})));
  assert.match(summary.headline, /3 条.*记录/);
  assert.match(summary.headline, /浏览 Skill/);
  assert.match(summary.headline, /等待中/);
  assert.doesNotMatch(summary.headline, /已执行|×3/);
});
