const assert = require('node:assert/strict');
const {test} = require('node:test');
const {attachmentReceiptBadges, supplementDeliveryIndex, supplementRecipients, supplementReceiptBadges,
       supplementWithdrawalButton} = require('../web/js/state.js');
const {api} = require('../web/js/api.js');

test('only live pending supplements offer withdrawal; old messages must not become pending on restart', () => {
  const event = {id:7, event_type:'user_interjection'};
  const note = {id:7, targets:['gpt']};
  const ledger = [{id:7, withdrawable:true, recipients:[{seat:'gpt',status:'pending'}]}];
  assert.equal(supplementDeliveryIndex([], [], null, true, [])(event), '');
  assert.equal(supplementDeliveryIndex([], [], null, true, [])({...event,withdrawn:true}), 'withdrawn');
  assert.equal(supplementDeliveryIndex([], [note], null, true, ledger)(event), 'pending');
  assert.match(supplementWithdrawalButton(ledger[0]), /data-withdraw-supplement="7"/);
  for (const receipt of [undefined, {id:7}, {...ledger[0],withdrawable:false}, {...ledger[0],withdrawn:true}]) {
    assert.equal(supplementWithdrawalButton(receipt), '');
  }
});

test('receipts survive run pagination and withdrawal keeps successful seats, without false read or retry claims', () => {
  const event = {id:7, event_type:'user_interjection'};
  const received = {seat:'gemini',run_id:502,status:'replied'};
  const ledger = [{id:7, recipients:[received]}];
  assert.equal(supplementDeliveryIndex([], [], null, true, ledger)(event), 'delivered');
  const withdrawn = [{id:7, withdrawn:true, recipients:[received,{seat:'gpt',status:'withdrawn'}]}];
  const status = supplementDeliveryIndex([], [], null, true, withdrawn)(event);
  assert.equal(status,'withdrawn');
  const html = supplementReceiptBadges(status, supplementRecipients([],withdrawn).get(7));
  assert.match(html, /@gemini · 已回复/);
  assert.match(html, /派发 #502/);
  assert.match(html, /@gpt · 已撤回/);
  assert.doesNotMatch(html, /已读|等待投递|待重送|待带入/);
  assert.match(supplementReceiptBadges(status, []), /已撤回/);
  assert.match(supplementReceiptBadges(status, [{seat:'gpt',status:'failed'}]), /请求失败.*已撤回/);
  assert.match(attachmentReceiptBadges([{participant_id:'gpt', status:'pending'}],status), /未发送/);
});

test('withdrawal uses the room, message and current workflow, with no missing confirmation treated as success', async t => {
  const calls = [];
  t.mock.method(global, 'fetch', async (path, init) => {
    calls.push([path, init.method, JSON.parse(init.body)]);
    return Response.json({ok:true, seq:7, withdrawn:calls.length < 3});
  });
  await api.withdrawSupplement('abc',7,17);
  await api.withdrawSupplement('xyz',7);
  assert.deepEqual(calls, [
    ['/api/chats/abc/events/7/withdraw','POST',{workflow_run_id:17}],
    ['/api/chats/xyz/events/7/withdraw','POST',{}],
  ]);
  await assert.rejects(api.withdrawSupplement('abc',7,17), /撤回/);
});

test('seat receipt records reflect sent, failed and replied states without private participants', () => {
  const sent = {id:5, participant_id:'writer1', actor:'provider', supplement_ids:[3], invoked_ms:4};
  const entries = supplementRecipients([
    {...sent, status:'completed'},
    {...sent, id:6, participant_id:'writer2', status:'failed'},
    {...sent, id:7, participant_id:'review', status:'running'},
    {...sent, id:8, participant_id:'private', visibility:'private', status:'completed'},
  ]).get(3);
  assert.deepEqual(entries.map(e => [e.seat, e.status]), [['writer1','replied'],['writer2','failed'],['review','included']]);
});

test('writer is pending even if another seat received its supplement', () => {
  const pending = [{id:7, targets:['writer']}];
  const runs = [{actor:'reviewer', supplement_ids:[7], invoked_ms:3, status:'completed'}];
  const status = supplementDeliveryIndex(runs, pending, 1, false);
  assert.equal(status({id:7,event_type:'user_interjection'}), 'pending');
  assert.equal(status({id:7,event_type:'workflow_seat_note'}), 'pending');
  const html = supplementReceiptBadges('pending', supplementRecipients(runs, [], pending).get(7));
  assert.match(html, /@reviewer · 已回复/);
  assert.match(html, /@writer · 等待投递/);
});

test('context received in a discussion does not hide pending implementation for the same seat', () => {
  const ledger = [{id:7, target_name:'代码实现', recipients:[
    {seat:'gpt',run_id:500,context_only:true,node_name:'讨论方案',status:'replied'},
    {seat:'gemini',run_id:489,previous:true,node_name:'代码实现',status:'replied'},
  ]}];
  const pending = [{id:7, targets:['gpt'],node_name:'代码实现'}];
  const entries = supplementRecipients([],ledger,pending).get(7);
  const html = supplementReceiptBadges('pending', entries);
  assert.match(html, /@gpt · 讨论方案.*参考/);
  assert.match(html, /@gpt · 代码实现.*等待投递/);
  assert.match(html, /@gemini · 上次运行 · 代码实现 · 已回复/);
  assert.doesNotMatch(html, /已读|已收到/);
});

test('an in-flight supplement waits for confirmation without a stale pending label or withdrawal control', () => {
  const pending = [{id:7,targets:['gpt']}];
  const ledger = [{id:7, sending:true, recipients:[
    {seat:'gemini',status:'replied',context_only:true},
    {seat:'gpt',status:'sending'},
  ]}];
  const status = supplementDeliveryIndex([],pending,null,true,ledger)({id:7,event_type:'user_interjection'});
  const html = supplementReceiptBadges(status, supplementRecipients([],ledger,pending).get(7));
  assert.match(html, /@gemini · 仅供参考 · 已回复/);
  assert.match(html, /@gpt · 发送中/);
  assert.doesNotMatch(html, /等待投递|待重送|待带入/);
  assert.match(supplementReceiptBadges(status, []), /发送中/);
  assert.equal(supplementWithdrawalButton({...ledger[0],withdrawable:true}), '');
});

test('a reference being sent to review does not mark the writer as sending', () => {
  const html = supplementReceiptBadges('sending', [
    {seat:'gemini',status:'sending',node_name:'审查',context_only:true},
    {seat:'gpt',status:'pending',node_name:'实现'},
  ]);
  assert.match(html, /@gemini · 审查 · 仅供参考 · 发送中/);
  assert.match(html, /@gpt · 实现 · 等待投递/);
  assert.doesNotMatch(html, /@gpt · 实现 · 发送中/);
});

test('merge a failed attempt and outstanding supplement into one seat receipt, including legacy runs', () => {
  const pending = [{id:7, targets:[]}];
  const run = {id:12, actor:'gemini', supplement_ids:[7], invoked_ms:3, status:'interrupted'};
  const failed = {seat:'gemini', run_id:12, status:'failed'};
  const render = (runs, recipients) => {
    const entries = supplementRecipients(runs, [{id:7, recipients}], pending);
    return supplementReceiptBadges('pending', entries.get(7));
  };
  for (const html of [render([run], [failed]), render([], [{...failed, run_status:'interrupted'}]),
                      supplementReceiptBadges('pending', supplementRecipients([run], [], pending).get(7))]) {
    assert.match(html, /@gemini · 请求已中断，待重送/);
    assert.doesNotMatch(html, /请求失败|已送达|待带入下一次请求/);
    assert.equal(html.match(/<span/g).length, 1);
  }
  assert.match(render([], [failed]), /未获回复，待重送/);
  assert.match(render([], [{...failed, run_status:'completed'}]), /回复未通过校验，待重送/);
  assert.match(supplementReceiptBadges('delivered', [failed]), /请求失败/);
  assert.match(supplementReceiptBadges('pending', []), /待带入下一次请求/);
  assert.match(supplementReceiptBadges('delivered', []), /已加入请求/);
  assert.equal(supplementReceiptBadges('对接人已回复', []), '');
});

test('only the seats still waiting get a retry notice and a successful retry replaces the failed receipt', () => {
  const pending = [{id:7, targets:['writer']}];
  const writer = {seat:'writer', status:'failed', run_id:5};
  const reviewer = {seat:'reviewer', status:'failed', run_id:6};
  const entries = supplementRecipients([], [{id:7, recipients:[writer, reviewer]}], pending);
  const html = supplementReceiptBadges('pending', entries.get(7));
  assert.match(html, /@writer · 未获回复，待重送/);
  assert.match(html, /@reviewer · 请求失败/);
  const runs = [5, 7].map(id => ({id, actor:'writer', supplement_ids:[7], invoked_ms:4, status:id === 5 ? 'interrupted' : 'completed'}));
  const done = supplementReceiptBadges('delivered', supplementRecipients(runs).get(7));
  assert.match(done, /@writer · 已回复/);
  assert.doesNotMatch(done, /中断|待重送/);
});

test('superseded supplements stay in history even if no request ever included them', () => {
  const runs = [{id:317, actor:'gemini', supplement_ids:[97000,97001], invoked_ms:3, status:'interrupted'}];
  const ledger = [
    {id:97000, superseded:true, recipients:[{seat:'gemini', status:'failed', run_id:317}]},
    {id:97001, superseded:true, recipients:[{seat:'gpt', status:'pending'}]},
    {id:97002, superseded:true, recipients:[]},
    {id:97019, recipients:[]},
  ];
  const pending = [{id:97019, targets:[]}];
  const status = supplementDeliveryIndex(runs, pending, null, true, ledger);
  const recipients = supplementRecipients(runs, ledger, pending);
  for (const {id} of ledger) {
    const delivery = status({id, event_type:'user_interjection'});
    const html = supplementReceiptBadges(delivery, recipients.get(id));
    if (id === 97019) {
      assert.equal(delivery, 'pending');
      assert.match(html, /待带入下一次请求/);
    } else {
      assert.equal(delivery, 'superseded');
      assert.match(html, /仅保留记录/);
      assert.doesNotMatch(html, /等待投递|待带入|待重送|已加入请求/);
    }
  }
  assert.equal(status({id:97002, event_type:'liaison_question'}), '');
});

test('superseded attachments retain actual reference history without claiming a pending send or read', () => {
  const attempts = [
    {participant_id:'gemini', run_id:317, status:'pending'},
    {participant_id:'gemini', run_id:316, status:'referenced', run_status:'interrupted'},
  ];
  const html = attachmentReceiptBadges(attempts, 'superseded');
  assert.match(html, /派发 #316 · 已附资料编号 · 请求已中断/);
  assert.match(html, /派发 #317 · 未发送/);
  assert.doesNotMatch(html, /待发送|已读/);
  assert.match(attachmentReceiptBadges(attempts, 'pending'), /引用待发送/);
});

test('an attachment shows the latest result per seat and has an expandable dispatch history', () => {
  const item = {participant_id:'gemini', status:'failed'};
  const html = attachmentReceiptBadges([
    {...item, run_id:12, status:'referenced', run_status:'interrupted'},
    {...item, run_id:10, run_status:'interrupted'},
    {...item, run_id:11, run_status:'failed', error:'被拒绝 <error>'},
    {...item, run_id:14, participant_id:'writer', run_status:'interrupted'},
  ]);
  assert.equal(html.match(/@gemini/g).length, 1);
  assert.match(html, /<summary[^>]*>.*@gemini · 已附资料编号.*3 次.*<\/summary>/);
  assert.match(html, /派发 #10 · 请求已中断/);
  assert.match(html, /派发 #11 · 引用失败/);
  assert.match(html, /派发 #12 · 已附资料编号 · 请求已中断/);
  assert.match(html, /@writer · 请求已中断/);
  assert.match(html, /&lt;error&gt;/);
  assert.doesNotMatch(html, /<error>/);
  assert.equal(attachmentReceiptBadges([]), '');
});
