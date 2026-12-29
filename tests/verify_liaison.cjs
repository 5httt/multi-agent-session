// Run against the temporary simulated workbench from tests/verify_web.py.
const assert = require('node:assert/strict');

module.exports = async (page, cfg, shot) => {
  const messages = [];
  page.on('request', r => {
    if (r.method() === 'POST' && r.url().endsWith('/messages')) messages.push(r.postDataJSON());
  });
  await page.click('[data-new-chat="' + cfg.pid + '"]');
  await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
      document.querySelectorAll('[data-comp-target]').length === 2);
  const cid = await page.getAttribute('[data-open-chat].active','data-open-chat');
  const view = () => page.evaluate(async cid => (await import('/js/api.js')).api.chatView(cid), cid);
  const send = async text => {
    await page.fill('#draft', text);
    await page.click('#btn-send');
    await page.waitForFunction(() => !document.querySelector('#draft').value);
  };
  const first = await view();
  assert.equal(first.chat.liaison,'gpt');
  assert.equal(await page.getAttribute('#contact-target','aria-pressed'), 'true');
  await send('先聊一下');
  await page.waitForSelector('#running-bar [data-focus-question]');
  assert.deepEqual(messages[0].targets, ['gpt']);
  assert.equal(messages[0].task, 'liaison');
  assert.equal((await view()).chat.phase, first.chat.phase);
  assert.equal((await view()).runs.length,1);
  await page.waitForSelector('#ask-progress');
  await page.locator('[data-contact-delivery]').filter({hasText:'等你授权'}).waitFor();
  assert.match(await page.innerText('#contact-progress'), /等你授权/);
  await shot('liaison-active');
  await page.click('#ask-progress');
  assert.match(await page.inputValue('#draft'), /进展/);
  await page.click('#btn-send');
  await page.locator('[data-contact-delivery]').filter({hasText:'排队中'}).waitFor();
  await page.click('#timeline [data-native-choice="1"]');
  await page.locator('[data-share-reply]').first().waitFor();
  await page.locator('#timeline [data-native-choice="1"]:enabled').last().click();
  await page.waitForFunction(() => document.querySelectorAll('[data-share-reply]').length === 2);
  assert.equal(new Set((await view()).runs.map(r=>r.binding_id)).size,1);
  await page.selectOption('#contact-seat','gemini');
  await page.waitForFunction(() => document.querySelector('#contact-target').textContent.toLowerCase().includes('gemini'));
  await page.fill('#draft','留在草稿中');
  await page.reload();
  await page.waitForSelector('#contact-target[aria-pressed=true]');
  await page.waitForFunction(() => document.querySelector('#contact-seat').value === 'gemini');
  assert.equal(await page.getAttribute('[data-open-chat].active','data-open-chat'), cid);
  assert.equal(await page.inputValue('#contact-seat'), 'gemini');
  assert.equal(await page.inputValue('#draft'), '留在草稿中');
  assert.equal(await page.evaluate(id => JSON.parse(localStorage.getItem('workbench.composer.'+id)).contact,cid), 'gemini');
  await page.locator('[data-share-reply]').first().click();
  assert.equal(await page.inputValue('#draft'), '留在草稿中');
  await page.evaluate(async id => (await import('/js/api.js')).api.coordination(id,{action:'liaison',seat:'gpt'}), cid);
  assert.equal((await view()).chat.liaison, 'gpt');
  await page.reload();
  await page.waitForFunction(() => document.querySelector('#contact-seat').value === 'gpt');
  assert.equal(await page.inputValue('#draft'), '留在草稿中');
  await page.waitForSelector('.target-warning');
  assert.equal(await page.isDisabled('#btn-send'),true);
  await page.click('#contact-target');
  assert.equal(await page.isDisabled('#btn-send'),false);
  await page.fill('#draft','');
  await page.locator('[data-share-reply]').first().click();
  assert.match(await page.inputValue('#draft'), /测试请求已处理/);
  assert.ok(await page.isVisible('[data-comp-all].selected'));
  assert.equal(messages.length,2);
  await page.click('#contact-target');
  await page.click('[data-comp-all]');
  await send('全队开始');
  assert.equal(messages.at(-1).task,undefined);
  assert.equal(messages.at(-1).targets,undefined);
  await page.waitForSelector('[data-comp-all].selected');
  assert.ok((await view()).runs.some(r=>r.role!=='direct'));
  await page.setViewportSize({width:390,height:780});
  await shot('liaison-mobile');
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  assert.ok(await page.isVisible('[data-comp-all]'));
  await page.setViewportSize({width:1366,height:850});
  await page.click('[data-new-chat="' + cfg.pid + '"]');
  await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
    document.querySelectorAll('[data-comp-target]').length === 2);
  const basic = await page.getAttribute('[data-open-chat].active','data-open-chat');
  await page.evaluate(async id => (await import('/js/api.js')).api.patchDiscussion(id,
    {max_rounds:1,manual_approval:false,execution:'serial'}), basic);
  assert.equal(await page.getAttribute('#contact-target','aria-pressed'), 'true');
  await page.click('[data-comp-all]');
  await send('接续写入验收');
  await page.waitForSelector('#group-continuation:visible');
  const before = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id), basic);
  assert.equal(before.chat.phase, 'done');
  const dest = page.locator('#group-continuation');
  assert.match(await dest.locator('option:checked').innerText(), /继续审查/);
  await dest.selectOption({index:1});
  assert.match(await dest.locator('option:checked').innerText(), /直接改代码/);
  await page.setViewportSize({width:390,height:780});
  await page.fill('#draft', '调整现有分页');
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await shot('group-continue-mobile');
  assert.ok(await page.evaluate(() => {
    const toast = document.querySelector('#delivery-toast');
    return toast.hidden || toast.getBoundingClientRect().bottom <= document.querySelector('#composer').getBoundingClientRect().top;
  }), '完成提醒不能挡住输入框和发送按钮');
  await page.setViewportSize({width:1366,height:850});
  await shot('group-continue');
  await send('调整现有分页');
  assert.ok(messages.at(-1).continuation);
  const busy = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id),basic);
  if (busy.runs.at(-1).status === 'running') assert.equal(busy.chat.phase, busy.runs.at(-1).role);
  await page.waitForFunction(token => document.querySelector('#group-continuation option')?.value &&
    document.querySelector('#group-continuation option').value !== token,
    before.stage_actions.continuations[0].token);
  const after = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id), basic);
  assert.equal(after.chat.phase,'done');
  assert.deepEqual(after.runs.slice(before.runs.length).map(r=>r.role),['backend','review']);
  assert.equal(after.chat.contract_id, before.chat.contract_id);
  await dest.selectOption({index:1});
  await send('暂停插话验收');
  await page.getByText('等待写入中插话',{exact:false}).first().waitFor();
  await page.emulateMedia({reducedMotion:'no-preference'});
  await page.evaluate(() => {
    window.insertionReceipts = [];
    window.insertionObserver = new MutationObserver(records => {
      for (const record of records) for (const el of record.addedNodes) {
        if (el.matches?.('svg.activity-trail[fill="var(--gemini)"]')) window.insertionReceipts.push(Number(el.dataset.receipt));
      }
    });
    window.insertionObserver.observe(document.body,{childList:true});
  });
  await send('再加个排序');
  assert.equal(messages.at(-1).continuation,undefined);
  await page.getByText('收到排序要求',{exact:false}).first().waitFor();
  await page.waitForFunction(() => window.insertionReceipts.length > 0);
  await page.fill('#draft','分页限制改成十行');
  await page.click('[data-pause-all]');
  await page.press('#draft','Enter');
  await page.waitForFunction(() => !document.querySelector('#draft').value);
  assert.ok(messages.at(-1).continuation);
  await page.waitForFunction(token => {
    const item = document.querySelector('#group-continuation option');
    return item && item.value !== token && item.textContent.includes('继续审查');
  }, after.stage_actions.continuations[0].token);
  const resumed = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id), basic);
  const fresh = resumed.runs.slice(after.runs.length);
  assert.deepEqual(fresh.map(r=>r.role),['backend','backend','review']);
  assert.equal(fresh[1].retry_of, fresh[0].id);
  assert.equal(resumed.chat.contract_id, before.chat.contract_id);
  const insertion = resumed.events.find(e=>e.event_type==='user_interjection' && e.text==='再加个排序');
  const receipt = resumed.events.find(e=>e.event_type==='supplement_delivered' && e.refs.includes(insertion.id));
  const flights = await page.evaluate(() => {
    window.insertionObserver.disconnect();
    return window.insertionReceipts;
  });
  assert.equal(flights.filter(id=>id===receipt.id).length,1,'本轮插话应显示一次实际投递');
  assert.equal(new Set(flights).size,flights.length,'同一回执只显示一次动效');
  assert.equal(messages.filter(m=>m.text==='分页限制改成十行').length,1);

  // Saving a graph in a serial writer must not interrupt it. The user can
  // change the destination after pausing without resuming that writer.
  await dest.selectOption({index:1});
  await send('暂停插话验收，随后转到画布');
  await page.getByText('等待写入中插话',{exact:false}).last().waitFor();
  await page.evaluate(async id => {
    const {api} = await import('/js/api.js');
    const graph = {
      nodes: [{id:'start',kind:'start'}, {id:'gate',module:'approval'}, {id:'end',kind:'end'}],
      edges: [{id:'s',source:'start',target:'gate',outcome:'next'},
              {id:'pass',source:'gate',target:'end',outcome:'approved'},
              {id:'fail',source:'gate',target:'end',outcome:'rejected'}],
    };
    await api.saveWorkflowDraft(id, {revision:0, graph});
    if ((await api.listWorkflowRuns(id)).runs.length) throw new Error('save interrupted basic writer');
  }, basic);
  await page.click('[data-pause-all]');
  await page.waitForFunction(() => document.querySelector('#group-continuation').textContent.includes('从头运行工作流'));
  assert.match(await dest.locator('option:checked').innerText(), /继续后端/);
  await dest.selectOption({label:'从头运行工作流 v1'});
  await page.fill('#draft','使用新工作流');
  assert.equal(await page.innerText('#send-label'), '发送并启动');
  await page.press('#draft','Enter');
  await page.waitForFunction(async id => {
    const view = await (await import('/js/api.js')).api.chatView(id);
    return view.stage_actions.wait_reason?.code === 'human_confirmation';
  }, basic);
  assert.ok(messages.at(-1).continuation);
  // A note waiting at a human gate can be withdrawn without resuming or deleting it.
  const note = await page.evaluate(async id => (await import('/js/api.js')).api.postMessage(id,
    {text:'撤回这条待投递的补充',client_request_id:'withdraw-at-gate'}), basic);
  const withdraw = `[data-withdraw-supplement="${note.seq}"]`;
  await page.click('#running-bar ' + withdraw);
  assert.match(await page.innerText('#confirm-message'), /已发出的请求会继续执行/);
  await page.click('#action-confirm [value="cancel"]');
  await page.click('#timeline ' + withdraw);
  await page.click('#confirm-submit');
  const original = page.locator('#message-' + note.seq);
  await original.getByText('已撤回', {exact:true}).waitFor();
  await page.locator(`.handoff-pill a[data-ref="${note.seq}"]`).filter({hasText:'#' + note.seq}).first().waitFor();
  assert.equal(await page.locator(withdraw).count(), 0);
  await page.reload();
  await original.getByText('已撤回', {exact:true}).waitFor();
  const retained = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id), basic);
  assert.equal(retained.stage_actions.wait_reason.code, 'human_confirmation');
  assert.ok(retained.events.some(e => e.id === note.seq && e.withdrawn));
  for (const resumeWithMessage of [false, true]) {
    await page.click('[data-new-chat="' + cfg.pid + '"]');
    await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
      document.querySelectorAll('[data-comp-target]').length === 2);
    const room = await page.getAttribute('[data-open-chat].active','data-open-chat');
    let flow = await page.evaluate(async ([id, fromGroup]) => {
      const {api} = await import('/js/api.js');
      const {revision} = await api.getWorkflowDraft(id);
      const graph = {
        nodes:[{id:'start',kind:'start'}, {id:'talk',module:'discussion',agents:['gemini'], task:'补充投递验收'}, {id:'end',kind:'end'}],
        edges:[{id:'a',source:'start',outcome:'next',target:'talk'}, {id:'b',source:'talk',outcome:'consensus',target:'end'}],
      };
      await api.saveWorkflowDraft(id,{revision,graph});
      return fromGroup ? null : api.startWorkflowRun(id,{request_id:'attachment-verify'});
    }, [room, resumeWithMessage]);
    if (resumeWithMessage) {
      await page.click('#tab-mode-workflow');
      await page.waitForSelector('#wf-stage [data-wf-node="talk"]');
      const saved = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
      await page.click('#wf-btn-save');
      const {revision} = await (await saved).json();
      await page.click('#tab-mode-chat');
      await page.click('[data-comp-all]');
      await page.locator('#contact-progress').filter({hasText:'工作流 v' + revision}).waitFor();
      await page.fill('#draft','按已保存的画布处理');
      await page.press('#draft','Enter');
      await page.getByText('等待补充清单', {exact:false}).first().waitFor();
      flow = await page.evaluate(async id => {
        const {api} = await import('/js/api.js');
        const {runs} = await api.listWorkflowRuns(id);
        return api.getWorkflowRun(id, runs[0].id);
      }, room);
      assert.equal(flow.revision, revision);
      assert.deepEqual(flow.entries[0].members, ['gemini']);
    }
    await page.getByText('等待补充清单', {exact:false}).first().waitFor();
    await page.click('[data-comp-all]');
    await page.setInputFiles('#composer-file-input', {name:'checklist.md',mimeType:'text/markdown',buffer:Buffer.from('sample')});
    await page.waitForSelector('#composer-attachments:not([hidden])');
    await send('查看清单');
    await page.getByText('收到清单编号', {exact:false}).first().waitFor();
    await page.evaluate(async ({room,flow}) => (await import('/js/api.js')).api.workflowRunAction(room,flow.id,
      {request_id:'pause',entry_id:flow.current_entry_id,action:'pause'}), {room,flow});
    await page.waitForSelector('[data-resume-supplements]');
    await page.locator('#phase-badge').filter({hasText:'已手动暂停'}).waitFor();
    assert.equal(await page.innerText('[data-resume-supplements]'), '带最新一条继续');
    await page.getByText('请求已中断，待重送', {exact:false}).first().waitFor();
    assert.doesNotMatch(await page.innerText('#timeline'), /补充已送达|请求失败|发送失败/);
    if (resumeWithMessage) {
      await page.click('[data-comp-all]');
      await page.fill('#draft','接着执行');
      assert.equal(await page.innerText('#send-label'), '发送并继续');
      assert.equal(await page.innerText('#contact-progress'), '发给全群 · 只带本条继续');
      await page.waitForSelector('#toast', {state:'hidden'});
      while (await page.isVisible('#delivery-toast')) await page.click('[data-report-close]');
      await shot('supplement-paused');
      await send('接着执行');
      assert.ok(messages.at(-1).resume_task_id);
    } else {
      await page.click('[data-resume-supplements]');
    }
    await page.getByText('带着清单继续', {exact:false}).first().waitFor();
    await page.waitForSelector('[data-resume-supplements]',{state:'hidden'});
    await page.waitForFunction(async id => (await (await import('/js/api.js')).api.chatView(id)).chat.phase === 'done',room);
    if (resumeWithMessage) {
      const earlier = page.locator('#timeline .msg-user-bubble').filter({hasText:'checklist.md'});
      await earlier.getByText('仅保留记录', {exact:true}).waitFor();
      assert.doesNotMatch(await earlier.innerText(), /待重送|待带入|等待投递|引用待发送/);
    }
    assert.equal(await page.evaluate(async id => (await (await import('/js/api.js')).api.listWorkflowRuns(id)).runs.length, room),1);
  }
  await page.click('[data-new-chat="' + cfg.pid + '"]');
  await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
    document.querySelectorAll('[data-comp-target]').length === 2);
  const room = await page.getAttribute('[data-open-chat].active','data-open-chat');
  const edit = page.locator('#contact-edit');
  await edit.waitFor();
  assert.equal(await edit.getAttribute('aria-pressed'), 'false');
  await page.fill('#draft', '保留待发送的草稿');
  await edit.click();
  await page.waitForSelector('#contact-edit[aria-pressed=true]:enabled');
  assert.equal(await page.inputValue('#draft'), '保留待发送的草稿');
  await page.reload();
  await page.waitForSelector('#contact-edit[aria-pressed=true]');
  await page.click('[data-comp-all]');
  assert.equal(await edit.isVisible(), false);
  await page.click('#contact-target');
  await send('模拟对接直改验收');
  await page.locator('[data-contact-delivery]').filter({hasText:'本轮变更 1 个文件'}).waitFor();
  const editReport = page.locator('.exec-report-card').filter({hasText:'inline-edit.py'});
  await editReport.locator('summary').click();
  assert.equal(await editReport.locator('[data-open-code-view]').count(), 0);
  await shot('liaison-edit');
  await editReport.locator('[data-file-path="inline-edit.py"]').click();
  await page.locator('#file-preview-pane .fp-line').filter({hasText:'新标题'}).waitFor();
  await page.click('#fp-close');
  const edited = await page.evaluate(async id => (await import('/js/api.js')).api.chatView(id), room);
  assert.equal(edited.chat.phase, first.chat.phase);
  assert.deepEqual(edited.runs.map(r => r.role), ['direct']);
  assert.equal(await page.evaluate(async id => (await (await import('/js/api.js')).api.listWorkflowRuns(id)).runs.length, room), 0);
  await page.selectOption('#contact-seat', 'gemini');
  await page.waitForSelector('#contact-edit[aria-pressed=false]:enabled');
  await page.selectOption('#contact-seat', 'gpt');
  await page.waitForFunction(() => !document.querySelector('#contact-seat').disabled &&
    document.querySelector('#contact-target').textContent.toLowerCase().includes('gpt'));
  await page.evaluate(async id => {
    const {api} = await import('/js/api.js');
    const {revision} = await api.getWorkflowDraft(id);
    const graph = {
      nodes:[{id:'start',kind:'start'}, {id:'talk',module:'discussion',agents:['gemini','gpt'], task:'占用恢复验收'}, {id:'end',kind:'end'}],
      edges:[{id:'a',source:'start',outcome:'next',target:'talk'}, {id:'b',source:'talk',outcome:'consensus',target:'end'}],
    };
    await api.saveWorkflowDraft(id,{revision,graph});
  }, room);
  assert.equal(await page.getAttribute('#contact-target','aria-pressed'), 'true');
  await send('模拟对接派发验收');
  assert.equal(messages.at(-1).task, 'liaison');
  const dispatch = page.locator('[data-contact-delivery]').filter({hasText:'已派发 · 工作流 #'});
  await dispatch.waitFor();
  await page.reload();
  await dispatch.waitFor();
  assert.equal(await page.evaluate(async id => (await (await import('/js/api.js')).api.listWorkflowRuns(id)).runs.length, room), 1);
  const reason = page.locator('#running-bar [data-wait-code="codex_busy"]');
  await reason.waitFor();
  for (const target of ['#phase-badge', '#workflow-mode-badge', '.chat-link.active .chat-status']) {
    await page.locator(target).filter({hasText:'Codex 会话被占用'}).waitFor();
  }
  assert.match(await reason.innerText(), /@gpt.*派发 #\d+/);
  assert.doesNotMatch(await reason.innerText(), /active writer/);
  await page.waitForSelector('#toast', {state:'hidden'});
  while (await page.isVisible('#delivery-toast')) await page.click('[data-report-close]');
  await shot('busy');
  await reason.locator('summary').click();
  assert.match(await reason.innerText(), /already has an active writer/);
  await shot('occupied');
  await page.setViewportSize({width:390,height:780});
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await shot('occupied-mobile');
  await page.setViewportSize({width:1366,height:850});
  await page.click('#tab-mode-workflow');
  const panel = page.locator('.wf-human-box [data-wait-code="codex_busy"]');
  await panel.waitFor();
  assert.match(await panel.innerText(), /@gpt.*派发 #\d+/);
  await panel.locator('summary').click();
  assert.match(await panel.innerText(), /already has an active writer/);
  await shot('busy-canvas');
  await page.click('#tab-mode-code');
  await page.locator('[data-code-pane="gpt"] .pane-status-chip').filter({hasText:'Codex 会话被占用'}).waitFor();
  await page.locator('[data-code-pane="gpt"] .wait-reason').filter({hasText:'未发送'}).waitFor();
  await page.click('#tab-mode-chat');
  await page.locator('#running-bar [data-wf-play="resume"]').click();
  await page.waitForFunction(async id => (await (await import('/js/api.js')).api.chatView(id)).chat.phase === 'done', room);
  await reason.waitFor({state:'hidden'});
  await page.locator('#phase-badge').filter({hasText:'Codex 会话被占用'}).waitFor({state:'hidden'});
  await page.locator('#workflow-mode-badge').filter({hasText:'Codex 会话被占用'}).waitFor({state:'hidden'});
  await page.locator('.chat-link.active .chat-status').filter({hasText:'Codex 会话被占用'}).waitFor({state:'hidden'});

  // The simulated reader cannot finish until both mention entry points reach this turn.
  await page.click('[data-new-chat="' + cfg.pid + '"]');
  await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
    document.querySelectorAll('[data-comp-target]').length === 2);
  const live = await page.getAttribute('[data-open-chat].active','data-open-chat');
  await send('@gpt 点名插话验收');
  await page.getByText('正在等点名', {exact:false}).first().waitFor();
  await send('@gpt 先看入口');
  const receipts = page.locator('[data-mention-delivery="@gpt"]').filter({hasText:'已插入本轮'});
  await receipts.first().waitFor();
  await page.click('[data-comp-target="gpt"]');
  await send('再看日志');
  await receipts.nth(1).waitFor();
  await page.locator('#timeline').getByText('本轮收到两次点名').first().waitFor();
  await page.reload();
  await receipts.nth(1).waitFor();
  const result = await page.evaluate(async id => (await (await import('/js/api.js')).api.chatView(id)), live);
  assert.deepEqual(result.runs.map(r => r.status), ['completed']);
  assert.equal(result.events.filter(e => e.event_type === 'mention_accepted').length, 2);
};
