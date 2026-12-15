'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state, toast, agentLabel, seatIdentity } = require('../web/js/state.js');
const { api } = require('../web/js/api.js');
const { openSeatModal } = require('../web/js/inspector.js');

const codex = {id:'gpt', name:'GPT', source_kind:'cli', client_name:'Codex'};
const buddy = {id:'wb', name:'WorkBuddy', source_kind:'acp', client_name:'WorkBuddy'};

function form(t, agent, existing = null) {
  const original = {...state};
  const originalDocument = global.document;
  t.after(() => {
    clearTimeout(toast._t);
    Object.assign(state, original);
    global.document = originalDocument;
  });
  const items = Object.fromEntries(['seat-form','seat-err','sf-agent','sf-tag','sf-id','sf-role',
    'sf-indisc','sf-model','sf-submit','sf-go-hub','sf-remove'].map(id => ['#'+id,{value:'', focus() {}}]));
  const dialog = { querySelector: key => items[key] || null, querySelectorAll: () => [] };
  const backdrop = {};
  const toasts = {};
  global.document = {getElementById:id => ({'modal-dialog':dialog,'modal-backdrop':backdrop,toast:toasts})[id]};
  Object.assign(state,{activeChatId:'chat', agents:[codex,buddy], modelsBySeat:new Map(),
    seatModelSerials:new Map(), expandedSeatId:null,
    modelsByAgent:new Map([[codex.id,{models:[{id:'a1',name:'Astra'}]}],
      [buddy.id,{models:[{id:'provider/a1',name:'Alpha · Astra'}]}]]),
    chatData:{chat:{id:'chat'},participants:[{id:'gpt',agent_id:'gpt',display_tag:'GPT'}]}});
  items['#sf-agent'].value = agent.id;
  let bound;
  openSeatModal(existing,agent,existing ? undefined : id => { bound = id; });
  const sent = [];
  t.mock.method(api,'getParticipantModels',async () => ({ models:[] }));
  t.mock.method(api,'addParticipant',async (cid,payload) => { sent.push({cid,...payload}); return payload; });
  t.mock.method(api,'patchParticipant',async (cid,id,payload) => { sent.push({cid,id,...payload}); return payload; });
  return { dialog,items,sent,bound:()=>bound,submit:()=>items['#seat-form'].onsubmit({preventDefault(){}}) };
}

test('join dialog keeps distinct seat ids and submits the selected provider-qualified model before binding', async t => {
  const f = form(t,codex);
  assert.match(f.dialog.innerHTML,/Codex · GPT/);
  assert.equal(f.items['#sf-id'].value,'gpt-2');
  assert.notEqual(f.items['#sf-tag'].value,'GPT');
  assert.match(f.items['#sf-model'].innerHTML,/Astra/);
  f.items['#sf-agent'].value = 'wb';
  f.items['#sf-agent'].onchange();
  assert.match(f.items['#sf-model'].innerHTML,/provider\/a1/);
  f.items['#sf-model'].value = 'provider/a1';
  const id = f.items['#sf-id'].value;
  await f.submit();
  assert.equal(f.sent[0].agent_id,'wb');
  assert.equal(f.sent[0].overrides.model,'provider/a1');
  assert.equal(f.bound(),id);
});

test('rebinding a seat to another client clears old account, provider, model and effort only', async t => {
  const f = form(t,buddy,{id:'dev',agent_id:'gpt',display_tag:'dev',overrides:{
    model:'astra',effort:'high',provider_id:'old',account_id:'old',temperature:0.4}});
  await f.submit();
  assert.deepEqual(f.sent[0].overrides,{model:null,effort:null,provider_id:null,account_id:null});
});

test('client names from the effective account remain distinct from registered names and seat IDs', t => {
  form(t,codex);
  assert.equal(agentLabel(codex),'Codex · GPT');
  assert.equal(agentLabel(buddy),'WorkBuddy');
  assert.equal(agentLabel({...codex,name:'Codex · Team'}),'Codex · Team');
  assert.equal(seatIdentity({id:'gpt-2',agent_id:'gpt',display_tag:'GPT 2'}).title,'Codex @gpt-2');
  state.accounts=[{id:'agy',client_name:'Antigravity'}];
  state.agents.push({id:'gemini',name:'Gemini',client_name:'Gemini CLI'});
  const seat = {id:'review',agent_id:'gemini',display_tag:'审查',overrides:{account_id:'agy',model:'pro'}};
  assert.deepEqual(seatIdentity(seat),{title:'Antigravity 审查 @review',client:'Antigravity',modelName:'pro'});
});

test('an archived seat id can be replaced and two simultaneous submits cannot create two seats', async t => {
  const f = form(t,codex);
  api.addParticipant.mock.mockImplementationOnce(async () => {
    throw Object.assign(new Error('席位 ID 已使用'),{status:409});
  });
  await f.submit();
  assert.equal(f.bound(),undefined);
  assert.equal(f.items['#sf-id'].value,'gpt-3');
  assert.equal(f.items['#sf-submit'].disabled,false);
  await Promise.all([f.submit(),f.submit()]);
  assert.equal(f.bound(),'gpt-3');
  assert.equal(f.sent.length,1);
});
