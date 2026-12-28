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
  assert.equal(catalog.length, 18);
  await page.click('#wf-btn-library');
  const search = page.locator('#wf-lib-search');
  await search.fill('找资料');
  await page.locator('[data-lib-apply="source_check"]').waitFor();
  await search.fill('修论文');
  await page.locator('[data-lib-apply="paper_revision"]').waitFor();
  assert.equal(await page.locator('#wf-lib-list [data-lib-apply]').count(), 1);
  await search.fill('');
  await page.selectOption('#wf-lib-category', {label:'决策'});
  await page.locator('[data-lib-apply="debate_verdict"]').waitFor();
  assert.equal(await page.locator('[data-lib-apply="paper_revision"]').count(), 0);
  await page.selectOption('#wf-lib-category', '');
  await page.setViewportSize({width:360,height:740});
  assert.ok(await page.locator('#wf-lib-list').evaluate(el=>el.scrollWidth <= el.clientWidth+1));
  await page.locator('#modal-dialog [data-close-modal]').first().click();
  await page.setViewportSize({width:1440,height:840});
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
    const labels = page.locator('#wf-stage [data-wf-edge] .wf-edge-pill');
    const overlaps = await labels.evaluateAll(elements => {
      const boxes = [...elements, ...document.querySelectorAll('#wf-stage [data-wf-node]')].map(el => el.getBoundingClientRect());
      return elements.filter((_, i) => boxes.some((b, j) => i !== j && boxes[i].left < b.right &&
        boxes[i].right > b.left && boxes[i].top < b.bottom && boxes[i].bottom > b.top)).map(el => el.closest("[data-wf-edge]").dataset.wfEdge);
    });
    assert.deepEqual(overlaps, [], item.name);
    if (item.id === 'discussion_implement' || item.id === 'quick_rework') {
      if (item.id === 'discussion_implement') {
        await page.locator('.toast').first().waitFor({state:'hidden'});
        await shot('branches');
      }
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
  await page.click('#wfs-rules summary');
  await page.click('#pm-default-rules');
  await page.waitForFunction(()=>document.querySelector('#pm-instructions').value.includes('编码前思考'));
  assert.equal(await page.locator('#pm-instructions').evaluate(el=>el.scrollTop),0);
  await page.click('#pm-submit');
  await page.locator('#wfs-rules summary').filter({hasText:'已设置'}).waitFor();
  assert.match(await page.inputValue('#wfs-input'), /手机号只保留后四位/);
  const started = page.waitForResponse(r => r.url().endsWith('/workflow/runs') && r.request().method() === 'POST');
  await page.click('#wfs-submit');
  const run = await (await started).json();
  await page.waitForSelector('[data-wf-select="approved"]:enabled');
  assert.deepEqual(await clipped(), [], '运行记录第一次打开即适配可见区域');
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
  assert.equal(await page.innerText('#wf-btn-save'), '设为本群默认');
  assert.equal(await page.innerText('#wf-btn-apply'), '设为默认并应用');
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
  await page.evaluate(async ([id, cid]) => (await import('/js/completion.js')).openReports(id, cid),
    [completed.completion.id, room]);
  const report = await page.innerText('[data-report-body]');
  assert.match(report, /工作汇报.*按定稿实现.*已确认导出范围.*模拟验收通过/s);
  assert.doesNotMatch(report, /WORKFLOW_RESULT/);
  await page.click('[data-close-reports]');

  // Cancel and then confirm a one-off edit. Neither action may replace the group default.
  const getDefault = () => page.evaluate(async cid => (await import('/js/api.js')).api.getWorkflowDraft(cid), room);
  const saved = await getDefault();
  await page.click('[data-wf-mode="draft"]');
  await page.waitForSelector('#wf-btn-start');
  await page.click('#wf-stage [data-wf-node="implement"] .wf-card-title');
  const oneOff = '本次只验证订单列表。';
  // Saving/revising a reusable template never changes this group's default or discards edits.
  const templateTask = '仅用于模板的步骤。';
  await page.fill('#wfi-task', templateTask);
  await page.click('#wf-btn-save-lib');
  assert.match(await page.innerText('#modal-dialog'), /不更改本群默认流程/);
  await page.fill('#wfsave-name', '仅存入工作流库');
  const created = page.waitForResponse(r => r.url().endsWith('/workflows') && r.request().method() === 'POST');
  await page.click('#wfsave-btn');
  const template = await (await created).json();
  await page.locator('#modal-dialog').waitFor({state:'hidden'});
  assert.equal(template.graph.nodes.find(n=>n.id==='implement').task, templateTask);
  assert.equal((await getDefault()).revision, saved.revision);
  assert.equal(await page.inputValue('#wfi-task'), templateTask);
  await page.fill('#wfi-task', oneOff);
  await page.click('#wf-btn-save-lib');
  assert.match(await page.innerText('[data-save-mode="update"]'), /仅存入工作流库/);
  const revised = page.waitForResponse(r => r.url().endsWith('/workflows/' + template.id) && r.request().method() === 'PUT');
  await page.click('#wfsave-btn');
  const replacement = await (await revised).json();
  await page.locator('#modal-dialog').waitFor({state:'hidden'});
  assert.equal(replacement.graph.nodes.find(n=>n.id==='implement').task, oneOff);
  assert.equal((await getDefault()).revision, saved.revision);
  // A visible historical run and the editor can hold different graphs.
  await page.click('[data-wf-mode="run"]');
  await page.click('#wf-btn-save-lib');
  assert.equal(await page.locator('[data-save-mode="update"]').count(), 0);
  await page.fill('#wfsave-name', '已完成的运行快照');
  const copied = page.waitForResponse(r => r.url().endsWith('/workflows') && r.request().method() === 'POST');
  await page.click('#wfsave-btn');
  const snapshot = await (await copied).json();
  await page.locator('#modal-dialog').waitFor({state:'hidden'});
  assert.equal(snapshot.graph.nodes.find(n=>n.id==='implement').task, changedTask);
  await page.click('[data-wf-mode="draft"]');
  assert.match(await page.innerText('#wf-btn-library'), /仅存入工作流库/);
  assert.match(await page.innerText('#wf-btn-start'), /仅本次运行/);
  await page.click('#wf-btn-start');
  await page.locator('#modal-dialog [data-close-modal]').last().click();
  assert.equal((await getDefault()).revision, saved.revision);
  await page.click('#wf-btn-start');
  const temporaryRun = page.waitForResponse(r => r.url().endsWith('/workflow/runs') && r.request().method() === 'POST');
  await page.click('#wfs-submit');
  const result = await temporaryRun;
  assert.ok(result.ok(), await result.text());
  const once = await result.json();
  assert.equal(once.temporary, true);
  assert.equal(once.nodes.implement.task, oneOff);
  await page.locator('.wf-ver-tag').filter({hasText:'仅本次运行'}).waitFor();
  assert.doesNotMatch(await page.innerText('#workflow-workspace'), /运行 v0/);
  const after = await getDefault();
  assert.equal(after.revision, saved.revision);
  assert.deepEqual(after.graph, saved.graph);
  await page.click('[data-wf-mode="draft"]');
  await page.click('#wf-stage [data-wf-node="implement"] .wf-card-title');
  assert.equal(await page.inputValue('#wfi-task'), oneOff);
};
