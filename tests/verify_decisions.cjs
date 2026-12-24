const assert = require('node:assert/strict');

module.exports = async function verifyDecisions(page, cfg, hold) {
  const view = '**/api/chats/' + cfg.room + '/view*';
  const other = page.locator('[data-open-chat]').filter({hasText:'整理接口约定'});
  const openOther = async () => {
    await other.click();
    await page.locator('#crumb-chat').filter({hasText:'整理接口约定'}).waitFor();
  };
  const openGate = async () => {
    await page.click('[data-open-chat="' + cfg.room + '"]');
    await page.waitForSelector('#gate-addendum');
  };
  let version = 1;
  await page.route(view, async route => {
    if (new URL(route.request().url()).searchParams.has('before')) return route.continue();
    const response = await route.fetch(), json = await response.json();
    json.chat.phase = 'awaiting_approval';
    json.proposals = [{version, status:'pending', summary_text:'方案 ' + version}];
    const question = json.events.findLast(e => e.kind === 'message');
    if (question) {
      question.event_type = 'agent_question';
      json.runs.find(run => run.id === question.run_id).status = 'waiting_user';
    }
    await route.fulfill({response, json});
  });
  await openOther();
  await openGate();
  await page.fill('.question-reply-input','保留这条待答意见');
  await page.selectOption('#gate-scope','frontend');
  await page.fill('#gate-addendum','沿用现有布局');
  await page.click('#gate-toggle-edit');
  await page.fill('#gate-edit-text','修改后的方案');
  await page.click('#gate-toggle-reject');
  await page.fill('#gate-reject-note','补充验收条件');
  await page.check('#gate-reject-fresh');
  await openOther();
  await openGate();
  assert.equal(await page.inputValue('#gate-addendum'),'沿用现有布局');
  assert.equal(await page.inputValue('#gate-edit-text'),'修改后的方案');
  assert.ok(await page.isVisible('#gate-edit-text'));
  assert.equal(await page.inputValue('#gate-reject-note'),'补充验收条件');
  assert.ok(!await page.isChecked('#gate-reject-fresh'));
  assert.equal(await page.inputValue('#gate-scope'),'frontend');
  assert.equal(await page.inputValue('.question-reply-input'),'保留这条待答意见');
  await openOther();
  version++;
  await openGate();
  assert.equal(await page.inputValue('#gate-addendum'),'');
  assert.equal(await page.inputValue('#gate-edit-text'),'方案 2');
  assert.equal(await page.inputValue('#gate-reject-note'),'');
  assert.ok(!await page.isVisible('#gate-edit-text'));

  const approval = hold(), submitted = hold();
  await page.route('**/proposals/2/approve', async route => {
    submitted.resolve();
    await approval.promise;
    await route.fulfill({json:{phase:'backend'}});
  }, {times:1});
  await page.click('#gate-approve-go');
  await submitted.promise;
  const finished = page.waitForResponse('**/proposals/2/approve');
  try {
    assert.ok(await page.isDisabled('#gate-reject-submit'));
    await openOther();
  } finally {
    approval.resolve();
  }
  await finished;
  await page.waitForSelector('#crumb-chat');
  assert.ok(await page.isVisible('#scroll-view'), 'a late approval switched the other chat to code');
  await page.unroute(view);
  await page.click('[data-open-chat="' + cfg.room + '"]');
  await page.waitForSelector('#timeline .msg-agent');
};
