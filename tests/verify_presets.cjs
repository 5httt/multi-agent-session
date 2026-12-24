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
    if (item.id === 'discussion_implement' || item.id === 'quick_rework') {
      const labels = page.locator('#wf-stage [data-wf-edge] .wf-edge-label');
      const overlaps = await labels.evaluateAll(elements => {
        const boxes = [...elements, ...document.querySelectorAll('#wf-stage [data-wf-node]')].map(el => el.getBoundingClientRect());
        return elements.filter((_, i) => boxes.some((b, j) => i !== j && boxes[i].left < b.right &&
          boxes[i].right > b.left && boxes[i].top < b.bottom && boxes[i].bottom > b.top)).map(el => el.textContent);
      });
      assert.deepEqual(overlaps, [], item.name);
      await page.click('#wf-stage [data-wf-node="review"] .wf-card-title');
      for (const target of ['next_stage', 'next_implement', 'needs_human']) {
        assert.equal(await page.locator('[data-wfi-route="' + target + '"]').count(), 1);
      }
      await page.click('[data-wfi-route="next_implement"]');
      assert.equal(await page.innerText('label[for="wfi-loops"]'), '最多推进次数');
      await page.uncheck('#wfi-loops-unlimited');
      const limit = Number(await page.inputValue('#wfi-loops'));
      const saved = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
      await page.click('#wf-btn-save');
      const edges = (await (await saved).json()).graph.edges;
      assert.equal(edges.find(e => e.id === 'next_implement').max_loops, limit);
      assert.equal(edges.find(e => e.id === 'next_stage').max_loops ?? null, null);
      assert.equal(edges.find(e => e.id === 'needs_human').target, null);
      await page.click('#wfi-close');
    }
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
  // An edit at the human gate must update this attempt without advancing it.
  const getRun = () => page.evaluate(async ([cid, id]) =>
    (await import('/js/api.js')).api.getWorkflowRun(cid, id), [room, run.id]);
  const pending = await getRun();
  await page.click('[data-wf-mode="draft"]');
  await page.click('#wf-stage [data-wf-node="implement"] .wf-card-title');
  const changedTask = '只导出匹配行，空结果保留表头。';
  await page.fill('#wfi-task', changedTask);
  const applied = page.waitForResponse(r => r.url().endsWith('/workflow/runs/' + run.id + '/actions') &&
    r.request().method() === 'POST' && r.request().postDataJSON().action === 'apply_draft');
  await page.click('#wf-btn-apply:enabled', {timeout:5000});
  const response = await applied;
  assert.equal(response.status(), 200, await response.text());
  const updated = await getRun();
  assert.equal(updated.status, 'waiting_human');
  assert.equal(updated.current_entry_id, pending.current_entry_id);
  assert.equal(updated.revision, pending.revision + 1);
  assert.equal(updated.nodes.implement.task, changedTask);
  await page.waitForSelector('[data-wf-mode="run"].active');
  await page.waitForSelector('[data-wf-select="approved"]:enabled');
  assert.match(await page.inputValue('#wf-act-note'), /空结果保留表头/);
  await page.click('[data-wf-select="approved"]');
  const deadline = Date.now() + 10000;
  let completed;
  do {
    completed = await getRun();
    if (completed.status === 'completed') break;
    await new Promise(resolve => setTimeout(resolve, 100));
  } while (Date.now() < deadline);
  assert.equal(completed.status, 'completed', completed.error || completed.status);
  assert.deepEqual(completed.entries.map(e => e.node_id), ['discussion','approval','implement','review']);
  assert.ok(completed.entries.at(-1).inputs.some(e => e.handoff?.includes('空结果保留表头')));
  assert.ok(completed.completion);
};
