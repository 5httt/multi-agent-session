const { test } = require('node:test');
const assert = require('node:assert/strict');
const { nativeApprovalHtml, summarizeToolEvents } = require('../web/js/state.js');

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
