// Run with python -B -m tests.verify_web --channel chromium --presets.
const assert = require('node:assert/strict');

module.exports = async function verifyPresets(page, room, shot) {
  await page.setViewportSize({width: 1440, height: 840});
  await page.locator('#timeline').getByText('我会按这三项验收').waitFor();
  await page.waitForSelector('#sse-indicator.live', {state:'attached'});
  await page.evaluate(() => document.fonts.ready);
  await shot('discussion');
  await page.click('#tab-mode-workflow');
  await page.waitForSelector('#wf-btn-library');
  const catalog = await page.evaluate(async () => (await (await import('/js/api.js')).api.listWorkflows()).workflows);
  assert.equal(catalog.length, 11);
  const delivery = catalog.find(w => w.id === 'approved_delivery');
  assert.ok(delivery);
  const clipped = () => page.locator('#wf-stage').evaluate(stage => {
    const box = stage.getBoundingClientRect();
    return [...stage.querySelectorAll('[data-wf-node], .wf-edge-label')].filter(el => {
      const r = el.getBoundingClientRect();
      return r.left < box.left || r.top < box.top || r.bottom > box.bottom || r.right > box.right;
    }).map(el => el.innerText || el.textContent);
  });
  for (const item of [...catalog.filter(w => w !== delivery), delivery]) {
    await page.click('#wf-btn-library');
    const card = page.locator('#wf-lib-list .wf-lib-card').filter({hasText: item.name}).filter({
      has: page.locator('[data-lib-apply="' + item.id + '"]'),
    });
    assert.ok((await card.innerText()).includes(item.category));
    const applied = page.waitForResponse(r => r.url().endsWith('/workflow/apply'));
    const validated = page.waitForResponse(r => r.url().endsWith('/workflow/validate'));
    await card.locator('[data-lib-apply]').click();
    const draft = await (await applied).json();
    const check = await (await validated).json();
    assert.equal(check.valid, true, JSON.stringify(check.errors));
    assert.equal(draft.graph.source_workflow_id, item.id);
    assert.deepEqual(draft.unbound_nodes, []);
    await page.locator('#wf-btn-library').getByText(item.name, {exact:true}).waitFor();
    assert.equal(await page.locator('#wf-stage [data-wf-node]').count(), item.node_count);
    assert.equal(await page.locator('#wf-stage .is-error').count(), 0);
    assert.equal(await page.locator('[data-wf-add-mod="inspect"]').count(), 1);
    if (draft.graph.nodes.every(n => n.position)) assert.deepEqual(await clipped(), [], item.name);
    if (item.id === 'fullstack_delivery') await shot('integration');
  }
  await page.click('#btn-theme');
  await page.click('#wf-btn-start');
  await page.fill('#wfs-input', '导出当前筛选结果，手机号只保留后四位。');
  const started = page.waitForResponse(r => r.url().endsWith('/workflow/runs') && r.request().method() === 'POST');
  await page.click('#wfs-submit');
  const run = await (await started).json();
  await page.waitForSelector('[data-wf-select="approved"]:enabled');
  assert.match(await page.innerText('.wf-human-box'), /人工拍板/);
  await page.click('#wf-toggle-left');
  await page.click('#wf-zoom-fit');
  await page.fill('#wf-act-note', '按方案执行。导出全部匹配订单，空结果保留表头。');
  await page.locator('#wf-act-note').blur();
  await page.locator('.toast').first().waitFor({state:'hidden'});
  assert.deepEqual(await clipped(), []);
  await shot('workflow');
  await page.click('[data-wf-select="approved"]');
  await page.waitForFunction(async ([cid, id]) => {
    const {api} = await import('/js/api.js');
    return (await api.getWorkflowRun(cid, id)).status === 'completed';
  }, [room, run.id], {polling: 100});
  const completed = await page.evaluate(async ([cid, id]) =>
    (await import('/js/api.js')).api.getWorkflowRun(cid, id), [room, run.id]);
  assert.deepEqual(completed.entries.map(e => e.node_id), ['discussion','approval','implement','review']);
  assert.ok(completed.entries.at(-1).inputs.some(e => e.handoff?.includes('空结果保留表头')));
  assert.ok(completed.completion);
};
