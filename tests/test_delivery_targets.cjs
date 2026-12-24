const assert = require('node:assert/strict');
const {test} = require('node:test');
const {attachmentReceiptBadges, supplementDeliveryIndex, supplementRecipients, supplementReceiptBadges} = require('../web/js/state.js');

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
