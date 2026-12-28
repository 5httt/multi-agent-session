// Run via verify_web.py with an isolated draft, simulated reviewer and real pointer events.
const assert = require('node:assert/strict');

module.exports = async function verifyWorkflowRoutes(page, cid, shot) {
  const openCanvas = async () => {
    await page.reload();
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    await page.click('#tab-mode-workflow');
    await page.waitForSelector('[data-wf-node="frontend"]');
  };
  // Hold at the selected destination so the single transition remains observable.
  await page.evaluate(async id => {
    const {api} = await import('/js/api.js');
    const {revision} = await api.getWorkflowDraft(id);
    await api.saveWorkflowDraft(id, {revision, graph: {
      viewport:{x:10,y:14,zoom:0.8},
      nodes:[
        {id:'start',kind:'start',position:{x:35,y:98}},
        {id:'review',module:'review',agents:['gemini'],task:'画布单线验收',position:{x:218,y:68}},
        {id:'end',kind:'end',position:{x:575,y:98}},
        {id:'backend',mode:'human',name:'后端修复',outputs:['completed'],position:{x:45,y:305}},
        {id:'frontend',mode:'human',name:'前端修复',outputs:['completed'],position:{x:414,y:305}},
      ],
      edges:[
        {id:'go',source:'start',target:'review',outcome:'next'},
        {id:'ok',source:'review',target:'end',outcome:'approved'},
        {id:'fix',source:'review',target:'backend',outcome:'changes_requested',condition:'后端需修改',loop:true},
        {id:'back',source:'backend',target:'review',outcome:'completed'},
        {id:'front',source:'frontend',target:'review',outcome:'completed'},
      ],
    }});
  }, cid);
  await openCanvas();
  const closeInspector = async () => {
    if (await page.isVisible('#wfi-close')) await page.click('#wfi-close');
  };
  const wire = async () => {
    await closeInspector();
    await page.hover('[data-wf-node="review"]');
    await page.dragAndDrop('[data-wf-handle="review:bottom"]', '[data-wf-node="frontend"]');
    await page.waitForSelector('[data-wf-pick-out="changes_requested"]');
  };
  await wire();
  await shot('workflow-route-menu');
  assert.ok(await page.isVisible('[data-wf-pick-new-branch]'), 'review must allow new branches while dragging');
  await page.click('[data-wf-pick-new-branch]');
  await page.fill('#wf-branch-name', '打回修改');
  await page.click('#wf-branch-save');
  await page.locator('#wf-branch-error').filter({hasText:'同名'}).waitFor();
  await page.fill('#wf-branch-name', '布局返工');
  await page.fill('#wf-branch-condition', '只有页面布局需要调整');
  await page.click('#wf-branch-save');
  const edges = page.locator('#wf-edges-layer [data-wf-edge]');
  await edges.filter({hasText:'布局返工'}).waitFor();
  assert.equal(await edges.count(), 6);

  // A second reason may go to the same node. One reason may have two destinations.
  await wire();
  assert.ok(await page.locator('[data-wf-pick-out]').filter({hasText:'布局返工'}).isDisabled());
  assert.match(await page.innerText('[data-wf-replace-edge="fix"]'), /后端修复/);
  await page.click('[data-wf-pick-out="changes_requested"]');
  await edges.nth(6).waitFor();
  await closeInspector();
  await page.click('#wf-edges-layer [data-wf-edge]:not([data-wf-edge="fix"]) .wf-edge-label:text("打回修改")');
  await page.fill('#wfi-edge-condition', '前端请求参数需修改');
  await page.locator('#wfi-edge-condition').blur();
  await closeInspector();
  await page.click('[data-wf-node="review"]');
  assert.equal(await page.inputValue('#wfi-route-policy'), 'reviewer');
  assert.equal(await page.inputValue('#wfi-route-agent'), '');
  await page.selectOption('#wfi-route-agent','gpt');
  await closeInspector();
  const override = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#wf-btn-save');
  assert.ok((await override).ok());
  await openCanvas();
  await page.click('[data-wf-node="review"]');
  assert.equal(await page.inputValue('#wfi-route-agent'), 'gpt');
  await shot('workflow-route-reviewer');
  await page.selectOption('#wfi-route-agent','');
  assert.match(await page.innerText('[data-wfi-route="fix"]'), /后端修复.*后端需修改/s);
  await page.selectOption('#wfi-route-policy', 'manual');
  const saved = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#wf-btn-save');
  assert.ok((await saved).ok());
  await openCanvas();
  const {graph, validation} = await page.evaluate(async id => {
    const {api} = await import('/js/api.js');
    const {graph} = await api.getWorkflowDraft(id);
    return {graph, validation:await api.validateWorkflow(id, {graph})};
  }, cid);
  const review = graph.nodes.find(node => node.id === 'review');
  assert.equal(review.route_policy, 'manual');
  const custom = review.outputs.find(id => review.output_labels[id] === '布局返工');
  assert.ok(custom);
  assert.equal(review.output_conditions[custom], '只有页面布局需要调整');
  const routes = out => graph.edges.filter(edge => edge.source === 'review' && edge.outcome === out);
  assert.deepEqual(routes('approved').map(e => e.target), ['end']);
  const fixes = routes('changes_requested');
  assert.deepEqual(fixes.map(e => [e.target,e.condition]), [['backend','后端需修改'],['frontend','前端请求参数需修改']]);
  assert.deepEqual(routes(custom).map(e => e.target), ['frontend']);
  assert.equal(await edges.count(), 7);
  assert.equal(await edges.filter({hasText:'打回修改'}).count(), 2);
  const curve = e => page.getAttribute('[data-wf-edge="' + e.id + '"] .wf-edge-path', 'd');
  assert.notEqual(await curve(fixes[1]), await curve(routes(custom)[0]), 'parallel returns must stay distinct');
  await shot('workflow-route-saved');
  assert.ok(validation.valid, JSON.stringify(validation.errors));

  // The simulated reviewer suggests "fix" (backend), but manual routing must honor the other choice.
  await page.click('#wf-btn-start');
  await page.click('#wfs-submit');
  const choices = page.locator('[data-wf-select="changes_requested"]');
  await choices.nth(1).waitFor();
  assert.match(await page.innerText('.wf-route-recommendations'), /后端修复.*建议先改后端/s);
  const second = fixes[1].id;
  const pick = page.locator('[data-wf-select="changes_requested"][data-wf-edge-id="' + second + '"]');
  assert.match(await pick.innerText(), /前端修复.*前端请求参数需修改/s);
  await page.fill('#wf-act-note', '只调整前端请求参数');
  await shot('workflow-route-choice');
  const action = page.waitForResponse(r => r.url().endsWith('/actions') && r.request().method() === 'POST');
  await pick.click();
  const response = await action;
  assert.equal(response.request().postDataJSON().edge_id, second);
  assert.ok(response.ok());
  const {id} = await response.json();
  const run = await page.evaluate(async ({cid,id}) =>
    (await import('/js/api.js')).api.getWorkflowRun(cid,id), {cid,id});
  assert.deepEqual(run.entries.map(e => e.node_id), ['review','frontend']);
  assert.deepEqual(run.entries[0].votes.map(v => v.edge_id), ['fix']);
  assert.equal(run.entries[0].edge_id, second);
  assert.equal(run.entries[0].target_node_id, 'frontend');
  assert.equal(run.entries[0].route_state, 'traversed');
  assert.equal(run.entries[0].route_actor, 'user');
  assert.equal(run.entries[0].handoff, '只调整前端请求参数');
  const checkSelected = async () => {
    assert.match(await page.innerText('[data-wf-chosen="' + second + '"]'), /前端修复/);
    await page.waitForSelector('#wf-edges-layer [data-wf-taken="' + second + '"]');
    assert.equal(await page.locator('[data-wf-taken="fix"]').count(), 0);
  };
  await checkSelected();
  await openCanvas();
  await checkSelected();
  await shot('workflow-route-taken');

  // Even legacy drafts keep the writer and send the decision to the designated reviewer.
  const crossReview = await page.evaluate(async ({cid,id,entry}) => {
    const {api} = await import('/js/api.js');
    await api.workflowRunAction(cid, id, {action:'cancel', entry_id:entry, request_id:'end-route-check'});
    const {revision} = await api.getWorkflowDraft(cid);
    await api.saveWorkflowDraft(cid, {revision, graph:{
      nodes:[{id:'start',kind:'start'},
        {id:'write',module:'implement',agents:['gpt','gemini'],task:'审查席位修复验收'},
        {id:'review',module:'review',agents:['gpt'],route_policy:'reviewer',route_agent:'gemini',task:'交叉审查验收',
          exclude_previous_writer:true,inputs:['write']},
        {id:'end',kind:'end'}],
      edges:[{id:'go',source:'start',target:'write',outcome:'next'},
        {id:'done',source:'write',target:'review',outcome:'completed'},
        {id:'ok',source:'review',target:'end',outcome:'approved'},
        {id:'fix',source:'review',target:'write',outcome:'changes_requested',loop:true}],
    }});
    return api.startWorkflowRun(cid, {request_id:'reviewer-repair'});
  }, {cid,id,entry:run.current_entry_id});
  const finished = await page.evaluate(async ([cid, id]) => {
    const {api} = await import('/js/api.js');
    const deadline = Date.now() + 10000;
    for (;;) {
      const state = await api.getWorkflowRun(cid, id);
      if (state.status !== 'running' || Date.now() >= deadline) return state;
      await new Promise(resolve => setTimeout(resolve, 75));
    }
  }, [cid, crossReview.id]);
  assert.equal(finished.status, 'completed', finished.error);
  assert.deepEqual(finished.entries.map(e => e.node_id), ['write', 'review']);
  assert.deepEqual(finished.entries[0].members, ['gpt','gemini']);
  const panel = finished.entries.at(-1);
  assert.deepEqual(panel.receipts.map(r => r.agent), ['gpt']);
  assert.deepEqual(panel.route_voters, ['gemini']);
  // Simulate an older run that was manually advanced without dispatching a review.
  const runUrl = '**/api/chats/' + cid + '/workflow/runs/' + crossReview.id;
  const legacy = structuredClone(finished);
  Object.assign(legacy.entries.at(-1), {members:[], task_id:null, route_actor:'user', receipts:[], votes:[], route_voters:[]});
  await page.route(runUrl, route => route.fulfill({json:legacy}));
  await page.reload();
  await page.waitForSelector('#sse-indicator.live', {state:'attached'});
  await page.click('#tab-mode-workflow');
  await page.click('[data-wf-mode="run"]');
  await page.click('#wf-stage [data-wf-node="write"]');
  assert.equal(await page.isDisabled('[data-wfi-execution="single"]'), true);
  await page.click('[data-edit-execution="write"]');
  assert.equal(await page.isEnabled('[data-wfi-execution="single"]'), true);
  await page.click('[data-wf-mode="run"]');
  const card = page.locator('#wf-stage [data-wf-node="review"]');
  await card.click();
  assert.match(await card.innerText(), /@gpt/);
  assert.match(await page.locator('.wf-entries-list').textContent(), /该次未派发审查/);
  const seat = id => page.locator('[data-wfi-toggle-seat="' + id + '"]');
  assert.equal(await seat('gpt').isDisabled(), true);
  await page.click('[data-edit-reviewer="review"]');
  assert.equal(await seat('gpt').isEnabled(), true);
  await seat('gemini').click();
  await seat('gpt').click();
  assert.match(await card.innerText(), /@gemini/);
  await seat('gpt').click();
  assert.equal(await card.locator('.wf-chip-label').count(), 2);
  assert.equal(await page.inputValue('#wfi-route-agent'), 'gemini');
  assert.equal(await page.locator('#wfi-excl-writer').count(), 0);
  assert.match(await page.innerText('.wf-route-editor'), /优先交叉审查/);
  const savedSeats = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#wf-btn-save');
  const draft = await (await savedSeats).json();
  assert.deepEqual(draft.graph.nodes.find(n => n.id === 'review').agents, ['gemini', 'gpt']);
  await page.unroute(runUrl);
  await page.click('#btn-toggle-inspector');
  await page.click('.ins-tab[data-tab="flow"]');
  const reviewer = page.locator('[data-flow-reviewer="review"]');
  assert.equal(await reviewer.inputValue(), 'gemini');
  assert.match(await page.innerText('[data-flow-step="write"]'), /自动交接/);
  assert.equal(await page.locator('#fl-rev, #fl-exec, [data-preset="classic"]').count(), 0);
  await reviewer.selectOption('');
  assert.match(await reviewer.locator('option:checked').innerText(), /本块第一席 · @gemini/);
  assert.equal(await page.inputValue('#wfi-route-agent'), '');
  await shot('flow-settings');
  await page.click('[data-edit-flow="review"]');
  await seat('gemini').click();
  assert.match(await page.innerText('#wfi-route-agent option:checked'), /本块第一席 · @gpt/);
  await page.click('#btn-toggle-inspector');
  assert.match(await reviewer.locator('option:checked').innerText(), /本块第一席 · @gpt/);
  await reviewer.selectOption('gpt-2');
  const put = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#fl-save-workflow');
  const savedFlow = await (await put).json();
  assert.equal(savedFlow.graph.nodes.find(n => n.id === 'review').route_agent, 'gpt-2');
  await page.reload();
  await page.waitForSelector('#sse-indicator.live', {state:'attached'});
  await page.click('#btn-toggle-inspector');
  await page.click('.ins-tab[data-tab="flow"]');
  assert.equal(await reviewer.inputValue(), 'gpt-2');
  await page.click('#btn-close-inspector');

  // A removed participant is absent from the chat picker but can still be first in a saved block.
  await page.evaluate(async cid => {
    const {api} = await import('/js/api.js');
    const {revision,graph} = await api.getWorkflowDraft(cid);
    Object.assign(graph.nodes.find(n => n.id === 'write'), {mode:'worktree',
      agents:['workbuddy','gpt','gemini'], agent_overrides:{workbuddy:{task:'旧分工'}}});
    await api.saveWorkflowDraft(cid, {revision, graph});
  }, cid);
  const openWrite = async () => {
    await page.reload();
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    await page.click('#tab-mode-workflow');
    await page.click('[data-wf-mode="draft"]');
    await page.click('#wf-stage [data-wf-node="write"]');
  };
  await openWrite();
  const removeMissing = page.locator('[data-wfi-remove-missing="workbuddy"]');
  assert.match(await removeMissing.innerText(), /已离群.*移除/);
  await removeMissing.click();
  assert.equal(await removeMissing.count(), 0);
  assert.match(await seat('gpt').innerText(), /1\./);
  assert.match(await seat('gemini').innerText(), /2\./);
  const cleanPut = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#wf-btn-save');
  const cleaned = (await (await cleanPut).json()).graph.nodes.find(n => n.id === 'write');
  assert.deepEqual(cleaned.agents, ['gpt','gemini']);
  assert.ok(!cleaned.agent_overrides?.workbuddy);
  await openWrite();
  assert.equal(await removeMissing.count(), 0);
  assert.equal(await page.locator('#wf-stage [data-wf-node="write"] .wf-chip-label').count(), 2);
  const single = page.locator('[data-wfi-execution="single"]');
  const parallel = page.locator('[data-wfi-execution="worktree"]');
  assert.equal(await parallel.getAttribute('aria-pressed'), 'true');
  await single.click();
  assert.equal(await single.getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('#wfi-merge-agent').count(), 0);
  await parallel.click();
  assert.equal(await parallel.getAttribute('aria-pressed'), 'true');
  assert.equal(await page.locator('#wfi-merge-agent').count(), 1);
  await single.click();
  const relayPut = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
  await page.click('#wf-btn-save');
  const relay = (await (await relayPut).json()).graph.nodes.find(n => n.id === 'write');
  assert.equal(relay.mode, 'single');
  assert.deepEqual(relay.agents, ['gpt','gemini']);
  await openWrite();
  assert.equal(await single.getAttribute('aria-pressed'), 'true');
  assert.match(await seat('gpt').innerText(), /1\./);
  assert.match(await seat('gemini').innerText(), /2\./);
  assert.match(await page.innerText('#wf-stage [data-wf-node="write"]'), /接力/);
  await single.scrollIntoViewIfNeeded();
  await shot('workflow-execution-mode');
  await page.click('#btn-toggle-inspector');
  await page.click('.ins-tab[data-tab="flow"]');
  await page.locator('[data-flow-step="write"]').waitFor();
  assert.equal(await page.locator('[data-flow-mode]').count(), 0);
  await page.click('#btn-close-inspector');
};
