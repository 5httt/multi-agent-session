const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state } = require('../web/js/state.js');
const { renderHub, pollPendingLogins } = require('../web/js/hub.js');
const { api } = require('../web/js/api.js');

function showAccounts(t, values) {
  const original = { ...state };
  const originalDocument = global.document;
  t.after(() => { Object.assign(state, original); global.document = originalDocument; });
  const body = { innerHTML: '', querySelector: () => null, querySelectorAll: () => [] };
  global.document = { getElementById: id => id === 'hub-body' ? body : null };
  Object.assign(state, {
    view:'hub', hubTab:'accounts', accounts:[], clients:[], agents:[], modelsByAgent:new Map(), ...values,
  });
  renderHub();
  return body.innerHTML;
}

test('account and registered views keep existing Pi bindings without exposing API imports', t => {
  const html = showAccounts(t, {
    clients:[{client_id:'gpt',client_name:'Codex',account_ids:['gpt']},
      {client_id:'pi',agent_id:'pi',client_name:'Pi',login_status:'configured'}],
    accounts:[{id:'gpt',client_name:'Codex',label:'Codex',status:'needs_login',agent_ids:['gpt']},
      {id:'gemini-cli',client_id:'gemini',client_name:'Gemini CLI',status:'needs_login'}],
    agents:[{id:'gpt',name:'GPT',client_name:'Codex',source_kind:'cli',login_account_id:'gpt'},
      {id:'pi',name:'Pi',source_kind:'custom_cli',source_config:{adapter:'pi',provider_id:'p'}}],
    providers:[{id:'p',name:'Team'}],
    modelsByAgent:new Map([['pi',{source:'pi',login_agent_id:'pi',provider_id:'p',auth_methods:[],
      can_refresh_models:true, models:[{id:'alpha',name:'Alpha',provider:'Team'}]}]]),
  });
  assert.match(html,/data-local-edit="gpt"/);
  assert.match(html,/data-acc-login="gemini-cli"/);
  assert.match(html,/data-local-edit="pi"/);
  assert.match(html,/Team/);
  state.hubTab='agents';
  renderHub();
  const agents = document.getElementById('hub-body').innerHTML;
  assert.match(agents,/Codex · GPT/);
  assert.match(agents,/data-edit-agent="pi"/);
  for (const view of [html, agents]) {
    assert.doesNotMatch(view,/data-local-auth="pi"|data-gemini-key|data-import-api|data-select-api|data-edit-agent-prov/);
  }
});

test('WorkBuddy keeps a safe desktop return path and native provider labels', t => {
  const {normalizeModelsResponse} = require('../web/js/state.js');
  const cat=normalizeModelsResponse({source:'acp',login_agent_id:'wb',login_status:'logging_in',
    login_url:'https://www.workbuddy.ai/login/started?platform=workbuddy-ai',auth_methods:[{id:'browser'}],
    model_options:[{id:'model-1',name:'Example',provider:'Studio A'}]});
  const html=showAccounts(t,{clients:[{client_name:'WorkBuddy',agent_id:'wb',login_status:'logging_in'}],
    modelsByAgent:new Map([['wb',cat]])});
  assert.match(html,/打开授权页/);
  assert.match(html,/返回 WorkBuddy/);
  assert.match(html,/data-local-check="wb"/);
  assert.match(html,/Studio A/);
  assert.match(html,/data-cancel-login="wb"/);
});

test('WorkBuddy labels a catalog of route names without guessing upstream models', t => {
  const html = showAccounts(t, {
    clients:[{client_name:'WorkBuddy',agent_id:'wb',login_status:'available'}],
    modelsByAgent:new Map([['wb',{source:'acp',login_agent_id:'wb',auth_methods:[],
      models:['Fast','Balanced','Primary','Deep'].map(name => ({id:name.toLowerCase(), name}))}]]),
  });
  assert.match(html,/未提供具体厂商和模型/);
  assert.doesNotMatch(html,/已登录/);
});

test('opening accounts checks an imported ACP client once and does not launch manual commands or Pi', async t => {
  const {switchHubTab} = require('../web/js/hub.js');
  const tracked = {id:'wb-import',name:'WorkBuddy',source_kind:'acp',
    source_config:{command:['node','wb.mjs'],discovered_from:'wb.mjs'}};
  const agents = [tracked, {...tracked,id:'stale-wb'}, {...tracked,id:'busy-wb'},
    {...tracked,id:'custom',source_config:{command:['manual']}},
    {id:'p-local',source_kind:'custom_cli',source_config:{adapter:'pi',command:['pi'],discovered_from:'pi'}}];
  const clients = agents.map(a => ({agent_id:a.id, client_name:a.name || 'Pi', source:a.source_kind,
    login_status:'unknown'}));
  Object.assign(clients[1],{catalog_stale:true,login_status:'needs_login'});
  Object.assign(clients[2],{catalog_stale:true,login_status:'logging_in'});
  showAccounts(t,{clients,agents});
  document.querySelectorAll = () => [];
  const checks = [];
  t.mock.method(api,'checkAgentCli',async aid => {
    checks.push(aid);
    clients.find(c => c.agent_id === aid).login_status = 'logged_in';
    return {login:'logged_in'};
  });
  t.mock.method(api,'listAgents',async () => ({agents}));
  t.mock.method(api,'listAccounts',async () => ({accounts:[],clients}));
  t.mock.method(api,'listProviders',async () => ({providers:[]}));
  t.mock.method(api,'getAgentCapabilities',async () => null);
  t.mock.method(api,'getAgentModels',async id => ({source:'acp',login_agent_id:id, login_status:'logged_in',
    auth_methods:[{id:'login'}],models:{'fast-model':{}},catalog_loaded:true}));
  switchHubTab('accounts');
  await new Promise(resolve => setImmediate(resolve));
  switchHubTab('accounts');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(checks,['wb-import','stale-wb']);
  const html = document.getElementById('hub-body').innerHTML;
  assert.match(html,/重新登录/);
  assert.match(html,/检查状态 \/ 刷新模型/);
});

test('registered local clients remain visible when an older accounts endpoint omits them', t => {
  const html = showAccounts(t, {
    clients:[{client_id:'claude',client_name:'Claude Code',account_ids:['claude']}],
    accounts:[{id:'claude',client_name:'Claude Code',label:'Claude Code',status:'needs_login'}],
    agents:[{id:'wb',name:'WorkBuddy',source_kind:'acp'}, {id:'pi',name:'pi',source_kind:'custom_cli',source_config:{adapter:'pi'}}],
  });
  assert.match(html, /WorkBuddy/);
  assert.match(html, /data-local-edit="pi"/);
  assert.match(html, /重启工作台/);
  assert.doesNotMatch(html, /data-local-auth="wb"/);
});

test('the account screen shows one status per profile and exposes the registered client login methods', t => {
  const html = showAccounts(t, {
    clients:[{client_id:'claude',client_name:'Claude Code',account_ids:['claude','isolated']},
      {client_id:'wb',client_name:'WorkBuddy',agent_id:'wb',login_status:'needs_login'}],
    accounts:[{id:'claude',client_name:'Claude Code',label:'Claude Code',status:'needs_login'},
      {id:'isolated',label:'测试号',status:'logged_in',config_dir:'test'}],
    agents:[{id:'wb',name:'WorkBuddy',source_kind:'acp'}],
    modelsByAgent:new Map([['wb',{login_agent_id:'wb',auth_methods:[{id:'portal',name:'账户授权'}],
      models:[{id:'native-model',name:'Native Model',efforts:['auto','high']}]}]]),
  });
  assert.equal((html.match(/>WorkBuddy</g) || []).length, 1);
  assert.equal((html.match(/>需登录</g) || []).length, 2);
  assert.equal((html.match(/>已登录</g) || []).length, 1);
  assert.match(html, /测试号/);
  assert.match(html, /data-local-auth="wb"/);
  assert.match(html, /value="portal"/);
  assert.match(html, /Native Model/);
  assert.match(html, /data-acc-login="isolated"/);
});

test('the pending client shows its authorization link only while it is actionable', t => {
  const { localLoginControls } = require('../web/js/hub.js');
  const cat = {login_agent_id:'wb',login_status:'logging_in',auth_methods:[{id:'portal',name:'网页登录'}]};
  const url = 'https://example.test/auth?a=1&b=2';
  const html = showAccounts(t, {
    clients:[{client_id:'wb',client_name:'WorkBuddy',agent_id:'wb',login_status:'logging_in',login_url:url}],
    modelsByAgent:new Map([['wb',cat]]),
  });
  assert.match(html, /href="https:\/\/example.test\/auth\?a=1&amp;b=2"/);
  assert.match(html, /打开授权页/);
  assert.doesNotMatch(localLoginControls({...cat, login_status:'logged_in'}), /打开授权页/);
  state.clients[0].login_url = 'javascript:alert(1)';
  assert.doesNotMatch(localLoginControls(cat), /href=|打开授权页/);
});

test('polling surfaces a delayed authorization URL while the client is still waiting', async t => {
  const client = {agent_id:'wb',client_name:'WorkBuddy',login_status:'logging_in'};
  showAccounts(t, {clients:[client]});
  t.mock.method(api, 'listAccounts', async () => ({
    clients:[{...client,login_url:'https://example.test/authorize'}],accounts:[],
  }));
  t.mock.method(api, 'getAgentModels', async () => ({login_agent_id:'wb',login_status:'logging_in'}));
  t.mock.method(api, 'getAgentCapabilities', async () => null);
  pollPendingLogins();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(document.getElementById('hub-body').innerHTML, /href="https:\/\/example.test\/authorize"/);
});
