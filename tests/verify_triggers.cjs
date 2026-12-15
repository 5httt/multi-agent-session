// Browser smoke test. The caller provides an isolated, seeded workbench.
const assert = require('node:assert/strict');
module.exports = async (page, cfg) => {
  await page.evaluate(async () => (await import('/js/triggers.js')).openTriggers());
  const dialog = page.locator('[data-triggers]');
  await dialog.locator('[data-add]').click();
  await dialog.locator('[name=event]').selectOption('external');
  await dialog.locator('[name=name]').fill('外部完成消息');
  await dialog.locator('[data-add-filter]').click();
  await dialog.locator('[name=filter-field]').selectOption('name');
  await dialog.locator('[name=filter-value]').fill('build');
  await dialog.locator('[name=prompt]').fill('请查看测试结果');
  await dialog.locator('button[type=submit]').click();
  const rule = dialog.locator('[data-rule]');
  await rule.waitFor();
  assert.match(await rule.textContent(), /外部完成消息/);
  await page.evaluate(async rid => {
    const response = await fetch('/api/chats/' + rid + '/signals', { method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({request_id:'ui-1',name:'build',text:'ok'}) });
    if (!response.ok) throw Error(await response.text());
  }, cfg.room);
  await page.evaluate(async rid => {
    for (let n=0; n<40; n++) {
      const data=await (await fetch('/api/chats/'+rid+'/triggers',{cache:'no-store'})).json();
      if (data.log.length) return;
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    throw Error('Missing trigger action');
  },cfg.room);
  await dialog.locator('[data-log]').click();
  await dialog.getByText('请查看测试结果').waitFor();
  await dialog.locator('[data-list]').click();
  const reloaded=page.waitForResponse(r=>r.url().endsWith('/triggers') && r.request().method()==='GET');
  await rule.locator('input').uncheck();
  await reloaded;
  await page.setViewportSize({width:390,height:844});
  await rule.locator('[data-edit]').click();
  await dialog.locator('[name=event]').waitFor();
  assert.ok(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await dialog.locator('[data-list]').click();
  await rule.locator('[data-delete]').click();
  await rule.locator('[data-delete]').click();
  await rule.waitFor({state:'detached'});
  await page.locator('[data-close-triggers]').click();
  await page.setViewportSize({width:1366,height:850});
};
