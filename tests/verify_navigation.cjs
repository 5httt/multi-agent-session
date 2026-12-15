const assert = require('node:assert/strict');

module.exports = async function verifyNavigation(page, cfg, shot) {
  const scroll = page.locator('#scroll-view');
  const position = () => scroll.evaluate(el => el.scrollTop);
  const room = '[data-open-chat="' + cfg.room + '"]';
  const other = page.locator('[data-open-chat]').filter({hasText:'整理接口约定'});
  const awayAndBack = async () => {
    await other.click();
    await page.locator('#crumb-chat').filter({hasText:'整理接口约定'}).waitFor();
    await page.click(room);
    await page.waitForSelector('#timeline .msg-agent',{state:'attached'});
  };
  await scroll.evaluate(el => { el.scrollTop = 1220; });
  await page.waitForSelector('#jump-latest');
  await awayAndBack();
  assert.ok(Math.abs(await position() - 1220) < 4, 'switching rooms lost reading position');
  // Follow a distant citation without Playwright scrolling its source into view.
  await page.locator('#timeline .msg-agent [data-ref]').last().evaluate(el => el.click());
  assert.ok(await page.isVisible('#back-to-read'), 'following a citation lost the return point');
  await page.click('#back-to-read');
  assert.ok(Math.abs(await position() - 1220) < 4, 'returning from a citation moved the reader');
  assert.ok(!await page.isVisible('#back-to-read'));
  await scroll.evaluate(el => { el.scrollTop = 1540; });
  await page.click('#tab-mode-code');
  await awayAndBack();
  await page.click('#tab-mode-chat');
  await page.waitForSelector('#timeline .msg-agent');
  await page.waitForFunction(() => document.querySelector('#scroll-view').clientHeight > 0);
  assert.ok(Math.abs(await position() - 1540) < 4, 'switching from code lost reading position');

  await page.click('#btn-find-message');
  await page.fill('#message-query','个用例');
  const result = page.locator('#timeline .find-current');
  await result.filter({hasText:'第 30 组'}).waitFor();
  await page.press('#message-query','Enter');
  await result.filter({hasText:'第 29 组'}).waitFor();
  await page.selectOption('#message-author', 'gpt');
  assert.match(await page.innerText('#message-count'), /15$/);
  await page.fill('#message-query','第 10 组');
  await result.filter({hasText:'第 10 组'}).waitFor();
  assert.equal(await page.evaluate(() => CSS.highlights.has('chat-match')),true);
  await shot('search');
  const seq = (await result.getAttribute('id')).split('-').at(-1);
  await page.fill('#message-query', '#'+seq);
  assert.equal(await result.getAttribute('id'), 'message-'+seq);
  await page.fill('#message-query', '#99999999');
  assert.equal(await result.count(),0);
  assert.ok(await page.isDisabled('#message-older'));
  await page.press('#message-query','Escape');
  assert.ok(!await page.isVisible('#message-find'));
  const before = await position();
  assert.ok(before > 100 && before < await scroll.evaluate(el => el.scrollHeight/2));
  await page.evaluate(async cid => (await import('/js/api.js')).api.postMessage(cid, {
    mode:'note', text:'先看完再读这条', client_request_id:'notice-when-scrolled'
  }),cfg.room);
  await page.locator('#jump-latest').filter({hasText:'1 条新消息'}).waitFor();
  assert.ok(Math.abs(await position() - before) < 4, 'a new message moved the reader');
  await page.reload();
  await page.waitForSelector('#timeline .msg-agent');
  assert.ok(Math.abs(await position() - before) < 4, 'reload lost reading position');
  await page.keyboard.press('Control+f');
  await page.fill('#message-query','先看完再读这条');
  await result.waitFor();
  await page.setViewportSize({width:360,height:780});
  assert.ok(await page.locator('#message-find').evaluate(el => el.scrollWidth <= el.clientWidth+1));
  await page.setViewportSize({width:1366,height:850});
  await awayAndBack();
  assert.ok(!await page.isVisible('#message-find'));
  await scroll.evaluate(el => { el.scrollTop = 0; });
  await page.click('#jump-latest');
  await page.waitForSelector('#jump-latest',{state:'hidden'});
};
