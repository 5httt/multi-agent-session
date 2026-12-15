const { test } = require('node:test');
const assert = require('node:assert/strict');
const { api } = require('../web/js/api.js');
const { state } = require('../web/js/state.js');
const { openPlanHistory } = require('../web/js/plan_history.js');

function modal(t) {
  const original = {document:global.document, cid:state.activeChatId, view:state.view};
  Object.assign(state, {activeChatId:'first',view:'chat'});
  const picker = {hidden:true}, select = {}, body = {textContent:'',innerHTML:'',isConnected:true}, close = {};
  const backdrop = {hidden:true};
  const dialog = {querySelector(selector) {
    return ({'[data-plan-list]':picker,'[data-plan-select]':select,'[data-plan-body]':body,'[data-close-modal]':close})[selector] || null;
  }};
  global.document = {getElementById:id => id === 'modal-dialog' ? dialog : backdrop};
  t.after(() => { global.document = original.document; Object.assign(state,{activeChatId:original.cid,view:original.view}); });
  return {picker,select,body};
}

test('empty and switched chats never display a previous group’s plans', async t => {
  const {body,picker} = modal(t);
  let resolve;
  t.mock.method(api,'getPlanHistory',async () => ({plans:[]}))
    .mock.mockImplementationOnce(() => new Promise(r => { resolve=r; }));
  const getDetail = t.mock.method(api,'getPlanDetail');
  const first = openPlanHistory();
  state.activeChatId = 'second';
  await openPlanHistory();
  resolve({plans:[{id:'stale',source:'legacy'}]});
  await first;
  assert.match(body.textContent, /暂无定稿/);
  assert.equal(picker.hidden,true);
  assert.equal(getDetail.mock.callCount(),0);
});

test('a missing history endpoint and a missing individual version have separate messages', async t => {
  const { body } = modal(t);
  const missing = () => Promise.reject(Object.assign(new Error('not found'),{status:404}));
  t.mock.method(api,'getPlanHistory',async () => ({plans:[{id:'legacy-3',source:'legacy',status:'approved'}]}))
    .mock.mockImplementationOnce(missing);
  t.mock.method(api,'getPlanDetail',missing);
  await openPlanHistory();
  assert.match(body.textContent,/重启工作台/);
  await openPlanHistory();
  assert.match(body.textContent,/此版本已不存在/);
});

test('selected versions show safe Markdown and addenda and ignore earlier detail responses', async t => {
  const {body,select} = modal(t);
  const latest = {id:'workflow-5',source:'workflow',version:2,status:'consensus',node_name:'讨论循环'};
  const first = {id:'discussion-1',source:'discussion',version:1,status:'approved'};
  const manual = {...latest,id:'workflow-3',decision_mode:'manual'};
  t.mock.method(api,'getPlanHistory',async () => ({plans:[latest,first,manual]}));
  let release;
  const getDetail=t.mock.method(api,'getPlanDetail',async (cid,id) => {
    assert.equal(cid,'first');
    if(id===latest.id) return new Promise(r => { release=r; });
    return {plan:{...first,body:'**目标** <script>x</script>\n\n用户拍板附言\n修订要求',addendum:'修订要求'}};
  });
  const opened = openPlanHistory();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(select.innerHTML,/画布.*讨论循环/);
  assert.match(select.innerHTML,/v2/);
  assert.match(select.innerHTML,/已达成共识/);
  assert.match(select.innerHTML,/人工拍板/);
  select.value = first.id;
  await select.onchange();
  release({plan:{...latest,body:'过期响应'}});
  await opened;
  assert.equal(getDetail.mock.callCount(),2);
  assert.match(body.innerHTML,/<strong>目标<\/strong>/);
  assert.match(body.innerHTML,/&lt;script&gt;/);
  assert.equal((body.innerHTML.match(/修订要求/g)||[]).length,1);
  assert.doesNotMatch(body.innerHTML,/过期响应/);
});
