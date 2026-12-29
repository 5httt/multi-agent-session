const assert = require('node:assert/strict');
const {test} = require('node:test');
const {recipientMode, contactDeliveries, mentionDeliveries, progressText} = require('../web/js/liaison.js');
const {chatTimelineEvents} = require('../web/js/state.js');

test('default, all, explicit seats and controls use independent routing', () => {
  const s = {composerTargets:[], composerMode:'soft', composerContact:null};
  for (const text of ['你好', '继续修改', '问 @amy 的任务进展如何', '']) assert.equal(recipientMode(s, text), 'contact');
  for (const text of ['@amy：还好吗', ' @amy 要说什么', '/权限', '/回答 #7 1', '暂停', '停止']) {
    assert.equal(recipientMode(s, text), 'command');
  }
  assert.equal(recipientMode({...s,composerContact:false}, '开始'), 'all');
  assert.equal(recipientMode({...s,composerMode:'note'}, '记录'), 'all');
  assert.equal(recipientMode({...s,composerTargets:['someone']}, 'hello'), 'seats');
});

test('native acceptance is separate from a reply and from a queued fallback', () => {
  const events = [
    {id:1,event_type:'liaison_question',owner_run_id:20},
    {id:2,event_type:'liaison_accepted',refs:[1]},
    {id:3,event_type:'liaison_question',owner_run_id:20},
    {id:4,event_type:'liaison_question',owner_run_id:20},
    {id:5,event_type:'liaison_uncertain',refs:[4]},
    {id:6,event_type:'liaison_question',owner_run_id:21},
  ];
  const runs = [{id:20,status:'running'}, {id:21,status:'interrupted'}, {id:22,source_id:3,status:'queued',role:'direct'}];
  const index = contactDeliveries(events, runs);
  assert.equal(index.get(1), '已插入本轮');
  assert.equal(index.get(3), '排队中');
  assert.equal(index.get(4), '未确认');
  assert.equal(index.get(6), '未确认');
  events.push({id:7, event_type:'liaison_reply', refs:[1]});
  assert.equal(contactDeliveries(events, runs).get(1), '已回复');
  runs[2].status = 'completed';
  assert.equal(contactDeliveries(events, runs).get(3), '已回复');
});

test('mentions show live insertion and queue status independently for each seat', () => {
  const question = {id:8, actor:'user', kind:'command', event_type:'user_command', target_agents:['pi-2','gpt']};
  const started = {id:9, actor:'pi-2', kind:'progress', event_type:'mention_pending', run_id:2, refs:[8]};
  const events = [question, started];
  const runs = [{id:2, participant_id:'pi-2', role:'single', status:'running'},
    {id:3, source_id:8, participant_id:'gpt', role:'direct', status:'queued'}];
  const labels = () => mentionDeliveries(events, runs).get(8);
  assert.deepEqual(labels(), [['pi-2','插话中'], ['gpt','排队中']]);
  started.event_type = 'mention_sending';
  assert.deepEqual(labels(), [['pi-2','插话中'], ['gpt','排队中']]);
  assert.deepEqual(chatTimelineEvents(events, runs), [question]);
  events.push({...started,id:10,event_type:'mention_accepted'});
  assert.deepEqual(labels(), [['pi-2','已插入本轮'], ['gpt','排队中']]);
  runs[1].status = 'running';
  const reply = {...started,id:11,kind:'message',event_type:'mention_reply'};
  events.push(reply);
  assert.deepEqual(labels(), [['pi-2','已回复'], ['gpt','回复中']]);
  assert.deepEqual(chatTimelineEvents(events, runs), [question,reply]);
  assert.equal(contactDeliveries(events, runs).has(8), false);
});

test('unconfirmed and rejected mentions never claim insertion, private and mismatched receipts are ignored', () => {
  const question = {id:1, actor:'user', event_type:'user_command', target_agents:['amy']};
  const pending = {id:2, actor:'amy', kind:'progress', event_type:'mention_pending', run_id:10, refs:[1]};
  const accepted = {...pending,id:3,event_type:'mention_accepted'};
  const runs = [{id:10,role:'review',actor:'amy',status:'interrupted'}];
  const events = [question, pending, {...accepted,visibility:'private'}, {...accepted,actor:'other'}];
  const labels = () => mentionDeliveries(events, runs).get(1);
  assert.deepEqual(labels(), [['amy','未确认']]);
  pending.event_type = 'mention_sending';
  assert.deepEqual(labels(), [['amy','未确认']]);
  runs.push({id:11,actor:'amy',role:'direct',source_id:1,status:'queued'});
  assert.deepEqual(labels(), [['amy','排队中']]);
  runs[1].visibility = 'private';
  runs[0].status = 'running';
  events.push({...pending,id:4,event_type:'mention_uncertain'});
  assert.deepEqual(labels(), [['amy','未确认']]);
  assert.deepEqual(chatTimelineEvents(events, runs), [question]);
  question.visibility = 'private';
  assert.equal(labels(), undefined);
});

test('a workbench receipt identifies the actual dispatch even after a disconnected reply', () => {
  const events = [
    {id:1,event_type:'liaison_question'},
    {id:2,event_type:'liaison_dispatch',refs:[1,4],tool_receipt:{result:{ok:true,question_id:1,
      action:'start_workflow',workflow_id:17,jobs:[{id:42,seat:'gpt'}]}}},
    {id:3,event_type:'liaison_reply',refs:[1]},
    {id:5,event_type:'liaison_question'},
    {id:6,event_type:'liaison_dispatch',refs:[5,7],tool_receipt:{result:{ok:true,question_id:5,
      action:'send_message',seq:7,status:'pending',target:'gemini'}}},
  ];
  const byId = contactDeliveries(events, [{id:9,role:'direct',source_id:1,status:'interrupted'}]);
  assert.equal(byId.get(1),'已派发 · 工作流 #17');
  assert.equal(byId.get(5),'已留言 @gemini · #7');
});

function contactReceipt(result, event = {}) {
  const events = [
    {id:1, event_type:'liaison_question'},
    {id:8, event_type:'liaison_dispatch', refs:[1,7], tool_receipt:{result:{
      ok:true, question_id:1, seq:7, summary:'SECRET', ...result}}, ...event},
  ];
  return contactDeliveries(events, []).get(1);
}

test('answers name the original question, not a seat or the new message', () => {
  for (const action of ['supplement', 'resume_workflow']) {
    assert.equal(contactReceipt({action, answered_seq:42, workflow_id:19, status:'running'}),
      '已答复 #42 并继续 · 工作流 #19');
  }
  assert.equal(contactReceipt({action:'answer_question', target:'123', run_id:4, run_ids:[4,5], status:'queued'}),
    '已答复 #123 · 派发 #4、#5 已排队');
  assert.equal(contactReceipt({action:'answer_question', target:'123', run_ids:[], status:'queued'}), '已答复 #123');
  assert.equal(contactReceipt({action:'supplement', answered_seq:42}), '已答复 #42 并继续');
  assert.equal(contactReceipt({action:'supplement', status:'pending'}), '已提交补充 #7');
});

test('a delegated choice distinguishes a new dispatch, another gate, and an end', () => {
  const choice = {action:'select_route', target:'SECRET_EDGE', workflow_id:19, route_label:'打回',
    target_name:'重做样片', wait_reason:{message:'SECRET'}, jobs:[{id:8,seat:'SECRET'}]};
  assert.equal(contactReceipt({...choice,status:'running'}),
    '代选「打回」→「重做样片」 · 工作流 #19 运行中 · 派发 #8');
  assert.equal(contactReceipt({...choice,status:'waiting_human',jobs:[]}),
    '代选「打回」→「重做样片」 · 工作流 #19 等待人工');
  assert.equal(contactReceipt({...choice,status:'completed',route_label:'拒绝',target_name:'结束',jobs:[]}),
    '代选「拒绝」→「结束」 · 工作流 #19 已完成');
  assert.equal(contactReceipt({...choice,status:'running',jobs:[{id:8}, {id:8}, {id:'SECRET'}, {id:9}, {id:10}]}),
    '代选「打回」→「重做样片」 · 工作流 #19 运行中 · 派发 #8、#9 等 3 项');
  assert.equal(contactReceipt({...choice,status:'unknown'}), '未确认');
});

test('private, failed and mismatched receipts never produce a success badge', () => {
  const answer = {action:'answer_question', target:'123', run_id:4, run_ids:[4], status:'queued'};
  for (const invalid of [{ok:false}, {ok:'false'}, {question_id:2}, {seq:9}, {error:'SECRET'}, {target:'SECRET'},
    {action:'select_route', workflow_id:17, status:'failed'}]) {
    assert.equal(contactReceipt({...answer,...invalid}), '未确认');
  }
  assert.equal(contactReceipt(answer,{tool_receipt:{status:'failed',result:{
    ...answer, ok:true, question_id:1, seq:7}}}), '未确认');
  assert.equal(contactReceipt(answer,{visibility:'private'}), '未确认');
  assert.equal(contactReceipt({...answer, run_ids:['SECRET']}), '已答复 #123');
});

test('progress needs no worker id from the user and never exposes hidden text or raw command', () => {
  const runs = [{id:1, actor:'a', status:'running',role:'single', workflow_node_name:'实现'},
    {id:2, actor:'b', status:'running',role:'review',visibility:'private'}];
  const buffers = new Map([[1,{lastTool:{label:'读取文件',paths:['src/app.js'],command:'SECRET'}}],
    [2,{lastTool:{label:'PRIVATE'}}]]);
  const text = progressText({runs,chat:{liaison:'a'}},buffers);
  assert.match(text, /实现.*读取文件.*app.js/);
  assert.doesNotMatch(text, /SECRET|PRIVATE/);
  buffers.get(1).lastTool = {raw:'SECRET',label:'SECRET'};
  assert.doesNotMatch(progressText({runs,chat:{liaison:'a'}},buffers), /SECRET|PRIVATE/);
  assert.equal(progressText({runs:[],chat:{liaison:'a'}},new Map()), '');
});
