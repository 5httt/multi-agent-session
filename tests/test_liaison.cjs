const assert = require('node:assert/strict');
const {test} = require('node:test');
const {recipientMode, contactDeliveries, progressText} = require('../web/js/liaison.js');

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
