// Pass the seeded page from verify_web.py. Uses local workbench records only.
const assert = require('node:assert/strict');
module.exports = async (page) => {
  const open = () => page.locator('#btn-coordination').click();
  await open();
  const body = page.locator('[data-coordination]');
  await body.locator('[data-co-assignments]').waitFor();
  assert.match(await body.locator('[data-co-assignments]').innerText(), /@gpt/);
  await body.locator('[data-co-tab="presets"]').click();
  const preset = body.locator('[data-builtin="external"] input');
  assert.equal(await body.locator('[data-builtin]').count(), 6);
  assert.ok(await preset.isChecked());
  const toggle = async enabled => {
    const saved = page.waitForResponse(r => r.url().endsWith('/triggers/presets/external') && r.request().method() === 'PATCH');
    await preset.setChecked(enabled);
    assert.ok((await saved).ok());
    await page.waitForFunction(expected => document.querySelector('#co-hook-count')?.textContent === String(expected), enabled ? 6 : 5);
  };
  await toggle(false);
  await page.keyboard.press('Escape');
  await page.locator('#co-open-hooks').click();
  await preset.waitFor();
  assert.equal(await preset.isChecked(), false);
  await toggle(true);
  await body.locator('[data-co-tab="activity"]').click();
  const signal = 'build.test.' + Date.now();
  await page.evaluate(async name => {
    const id=document.querySelector('[data-open-chat].active').dataset.openChat;
    const res=await fetch('/api/chats/'+id+'/signals',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name,request_id:name,text:'BODY_MUST_STAY_PRIVATE'})});
    if(!res.ok)throw Error(await res.text());
  }, signal);
  await body.locator('[data-co-feed]').getByText(signal,{exact:false}).waitFor();
  assert.ok(!(await body.innerText()).includes('BODY_MUST_STAY_PRIVATE'));
  await page.locator('#co-summary').filter({hasText:signal}).waitFor();
  await body.locator('[data-co-tab="presets"]').click();
  await toggle(false);
  assert.ok(!(await page.innerText('#co-summary')).includes(signal));
  await toggle(true);
  await body.locator('[data-template="implementation_supplement"]').click();
  const editor = page.locator('[data-triggers] form');
  assert.equal(await editor.locator('[name=event]').inputValue(), 'implementation_supplement');
  assert.equal(await editor.locator('[name=action]').inputValue(), 'dispatch_message');
  assert.equal(await editor.locator('[name=target]').inputValue(), '');
  await editor.locator('button[type=submit]').click();
  const rule = page.locator('[data-triggers] [data-rule]').filter({hasText:'实现补充交给调度'});
  await rule.waitFor();
  await rule.locator('[data-delete]').click();
  await rule.locator('[data-delete]').click();
  await rule.waitFor({state:'detached'});
  await page.locator('[data-close-triggers]').click();
  await open();
  await body.locator('[data-settings]').click();
  await body.locator('[name=enabled]').check();
  await body.locator('[name=coordinator]').selectOption('gpt');
  await body.locator('button[type=submit]').click();
  await body.getByText('调度 · @gpt').waitFor();
  const add = async (name, depends) => {
    await body.locator('[data-create]').click();
    await body.locator('[name=title]').fill(name);
    await body.locator('[name=owner]').selectOption('gpt');
    if(depends) await body.locator('[name=dependency]').first().check();
    await body.locator('button[type=submit]').click();
    await body.locator('[data-task]').filter({hasText:name}).waitFor();
  };
  await add('核对接口',false);
  await add('复核结果',true);
  const row=name=>body.locator('[data-task]').filter({hasText:name});
  await row('复核结果').getByText('等待依赖').waitFor();
  await row('核对接口').locator('[data-edit]').click();
  await body.locator('[name=status]').selectOption('completed');
  await body.locator('[name=summary]').fill('接口测试通过');
  await body.locator('[name=artifacts]').fill('tests/test_coordination.py');
  await body.locator('button[type=submit]').click();
  await row('复核结果').getByText('待处理').waitFor();
  await page.setViewportSize({width:390,height:844});
  assert.ok(await body.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await body.locator('[data-co-tab="presets"]').click();
  await preset.waitFor();
  assert.ok(await body.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  assert.ok(await page.locator('#collaboration-bar').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await body.locator('[data-triggers-open]').click();
  await page.locator('[data-triggers]').waitFor();
  await page.locator('[data-close-triggers]').click();
  await open();
  await body.locator('[data-settings]').click();
  await body.locator('[name=enabled]').uncheck();
  await body.locator('[name=coordinator]').selectOption('');
  await body.locator('button[type=submit]').click();
  await body.locator('[data-reports-open]').click();
  await body.waitFor({state:'detached'});
  await page.keyboard.press('Escape');
  await page.setViewportSize({width:1366,height:850});
};

// Exercise an independent, two-seat final review twice on the same workflow.
module.exports.verifyCompletion = async (page, cfg) => {
  const active = '[data-open-chat].active';
  const previous = await page.getAttribute(active, 'data-open-chat');
  await page.click('[data-new-chat="' + cfg.pid + '"]');
  await page.waitForFunction(id => {
    const cid = document.querySelector('[data-open-chat].active')?.dataset.openChat;
    return cid && cid !== id && document.querySelectorAll('[data-comp-target]').length === 2;
  }, previous);
  const cid = await page.getAttribute(active, 'data-open-chat');
  const live = () => page.waitForSelector('#sse-indicator.live', {state:'attached'});
  await live();
  const run = await page.evaluate(async id => {
    const {api} = await import('/js/api.js');
    const {revision} = await api.getWorkflowDraft(id);
    const graph = {
      nodes:[{id:'start',kind:'start'},
        {id:'review',module:'review',agents:['gemini','gpt'],route_policy:'auto',task:'双席终审验收'},
        {id:'end',kind:'end'}],
      edges:[{id:'next',source:'start',target:'review',outcome:'next'},
        {id:'ok',source:'review',target:'end',outcome:'approved'},
        {id:'no',source:'review',target:'end',outcome:'changes_requested'}],
    };
    await api.saveWorkflowDraft(id,{revision,graph});
    return api.startWorkflowRun(id,{request_id:'verify-two-reviews'});
  }, cid);
  const toast = page.locator('#delivery-toast');
  const cards = page.locator('#timeline [data-completion-id]');
  const picker = page.locator('[data-report-picker]');
  const report = page.locator('[data-report-body]');
  const checkReport = async n => {
    await report.getByText('终审通过').waitFor();
    const sections = report.locator('section');
    assert.equal(await sections.count(), 2);
    for (const name of ['gemini','gpt']) {
      const seat = sections.filter({hasText:'@' + name});
      await seat.getByText(name + ' 第 ' + n + ' 次核对交付清单通过').waitFor();
      const content = await seat.innerText();
      for (const line of ['已验证接口返回 200', '后续补充示例', '未验证离线模式']) {
        assert.ok(content.includes(name + ' ' + line));
      }
      assert.ok(!content.includes('第 ' + (3 - n) + ' 次'));
    }
  };
  const checkToast = async n => {
    await toast.filter({hasText:/工作流 .*已完成.*有待关注事项/}).waitFor();
    assert.ok(await toast.evaluate(el => el.getBoundingClientRect().top > innerHeight / 2));
    await toast.locator('[data-report-view]').click();
    await checkReport(n);
    assert.equal(await picker.locator('option').count(), n);
    assert.equal(await toast.isVisible(), false, 'one notification per completion');
    return picker.inputValue();
  };
  const first = await checkToast(1);
  await page.click('[data-close-reports]');
  await cards.first().waitFor();
  assert.equal(await cards.first().getAttribute('data-completion-id'), first);
  await page.reload();
  await live();
  await cards.first().waitFor();
  const followup = page.locator('[data-wf-followup="current"]:visible').first();
  await followup.waitFor();
  assert.equal(await toast.isVisible(), false, 'reload must not repeat the previous delivery');
  assert.equal(await followup.getAttribute('data-flow-id'), String(run.id));
  await followup.click();
  const second = await checkToast(2);
  assert.notEqual(first, second);
  await picker.selectOption(first);
  await checkReport(1);
  await page.click('[data-close-reports]');
  await cards.nth(1).waitFor();
  assert.deepEqual(await cards.evaluateAll(nodes => nodes.map(el => el.dataset.completionId)), [first, second]);
  assert.equal(await toast.isVisible(), false);
};
