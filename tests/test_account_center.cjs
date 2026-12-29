const { test } = require('node:test');
const assert = require('node:assert/strict');
const { state } = require('../web/js/state.js');
const { renderHub, pollPendingLogins } = require('../web/js/hub.js');
const { api } = require('../web/js/api.js');
const { renderInspector } = require('../web/js/inspector.js');

function showProject(t, values) {
  const original = { ...state };
  const originalDocument = global.document;
  t.after(() => { Object.assign(state, original); global.document = originalDocument; });
  const buttons = [];
  const body = {
    dataset: {}, contains: () => false, querySelector: () => ({addEventListener(){},closest(){return null;}}),
    querySelectorAll: selector => {
      if (selector !== '[data-quota-refresh]') return [];
      buttons.length = 0;
      for (const match of body.innerHTML.matchAll(/data-quota-refresh="([^"]+)"/g)) {
        buttons.push({dataset: {quotaRefresh: match[1]}});
      }
      return buttons;
    },
    buttons,
  };
  global.document = { getElementById: id => id === 'inspector-body' ? body : null };
  Object.assign(state, {
    view:'chat', inspectorTab:'project', activeProjectId:'p', activeChatId:'c',
    projectDetails:new Map([['p',{id:'p', name:'Project', path:'/p', members:[{runner:'claude',client_name:'Claude'}]}]]),
    agents:[], accounts:[], providers:[], clients:[], modelsByAgent:new Map(), modelsBySeat:new Map(), ...values,
  });
  renderInspector(true);
  return body;
}

test('project reports current seats, including non-discussants, and queries only the selected account on demand', async t => {
  const called = [];
  t.mock.method(api, 'accountQuota', async id => {
    called.push(id);
    return {windows:[{minutes:300,remaining_percent:0},{minutes:10080,remaining_percent:65}]};
  });
  const body = showProject(t, {
    chatData:{chat:{id:'c'},participants:[
      {id:'dev',agent_id:'gpt',project_agent_id:'writer',project_overrides:{account_id:'other',model:'project'},
       overrides:{account_id:'work',model:'seat',effort:'high'}},
      {id:'qa',agent_id:'writer',project_overrides:{account_id:'work',model:'project'}},
      {id:'pi-2',agent_id:'pi',display_tag:'助手 <A>',in_discussion:false},
    ]},
    agents:[{id:'writer',runner:'gpt',client_name:'Codex',login_account_id:'other',model:'base'},
      {id:'pi',client_name:'Pi',source_kind:'custom_cli',model:'flash'}],
    accounts:['other','work'].map(id => ({id,runner:'gpt',label:id,client_name:'Codex',status:'logged_in'})),
    modelsByAgent:new Map([['pi',{login_status:'configured',models:[{id:'flash',name:'DeepSeek Flash'}]}]]),
  });
  assert.doesNotMatch(body.innerHTML,/Claude|运行器同步|全部同步|data-sync-one|data-quota-refresh="other"/);
  assert.match(body.innerHTML,/Codex @dev[\s\S]*seat · 高/);
  assert.match(body.innerHTML,/data-configure-seat="qa"[\s\S]*project · 自动/);
  assert.match(body.innerHTML,/Pi 助手 &lt;A&gt; @pi-2[\s\S]*DeepSeek Flash[\s\S]*已配置认证[\s\S]*不支持查询额度/);
  assert.deepEqual(called,[]);
  await body.buttons[0].onclick();
  assert.deepEqual(called,['work']);
  assert.equal(body.innerHTML.match(/5 小时额度剩余 0%/g).length,2);
  assert.equal(body.innerHTML.match(/周额度剩余 65%/g).length,2);
  state.chatData = null;
  renderInspector();
  assert.doesNotMatch(body.innerHTML,/data-project-seat|Claude|周额度/);
});

test('project resolves the active account alias without mixing Gemini CLI, Antigravity or API quotas', async t => {
  const checks = [];
  t.mock.method(api, 'accountCheck', async id => checks.push(id));
  t.mock.method(api, 'accountLogin', async () => assert.fail('quota checks cannot start login'));
  const body = showProject(t, {
    chatData:{chat:{id:'c'},participants:[
      {id:'gemini',agent_id:'gemini',overrides:{account_id:'gemini'}},
      {id:'cli',agent_id:'gemini',overrides:{account_id:'gemini-cli'}},
      {id:'api',agent_id:'gemini',overrides:{provider_id:'team'}},
    ]},
    agents:[{id:'gemini',runner:'gemini',login_account_id:'google-quota',client_name:'Antigravity'}],
    accounts:[
      {id:'gemini',login_account_id:'google-quota',client_name:'Antigravity'},
      {id:'google-quota',runner:'gemini',client_id:'antigravity',client_name:'Antigravity',status:'logged_in',detail:'周额度剩余 45%'},
      {id:'gemini-cli',runner:'gemini',client_id:'gemini',client_name:'Gemini CLI',status:'needs_login'},
    ],
    providers:[{id:'team',name:'Team API'}],
  });
  assert.match(body.innerHTML,/Antigravity @gemini[\s\S]*周额度剩余 45%/);
  assert.match(body.innerHTML,/Gemini CLI @cli[\s\S]*需登录/);
  assert.match(body.innerHTML,/Team API @api/);
  assert.deepEqual(body.buttons.map(b => b.dataset.quotaRefresh),['google-quota']);
  assert.deepEqual(checks, []);
  await body.buttons[0].onclick();
  assert.deepEqual(checks, ['google-quota']);
  state.accounts[1].status = 'quota_exhausted';
  state.accounts[1].detail = '周额度剩余 0%';
  renderInspector();
  assert.match(body.innerHTML,/额度耗尽[\s\S]*周额度剩余 0%/);
});

test('project displays missing profiles and unavailable quotas without falling back to another account', async t => {
  t.mock.method(api, 'accountQuota', async () => ({detail:'暂未取得账号额度'}));
  const body = showProject(t, {
    chatData:{chat:{id:'c'},members:[{runner:'gpt',settings:{model:'inherited',effort:'low'}}],participants:[
      {id:'gpt',agent_id:'gpt',overrides:{account_id:'gone'}},
      {id:'dev',agent_id:'gpt'},
    ]},
    agents:[{id:'gpt',runner:'gpt',client_name:'Codex',login_account_id:'pending'}],
    accounts:[{id:'pending',runner:'gpt',status:'unknown'}],
  });
  assert.match(body.innerHTML,/inherited · 低[\s\S]*账号信息待确认/);
  assert.deepEqual(body.buttons.map(b => b.dataset.quotaRefresh),['pending']);
  await body.buttons[0].onclick();
  assert.match(body.innerHTML,/暂未取得账号额度/);
  assert.doesNotMatch(body.innerHTML,/剩余 0%/);
});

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
  assert.match(html,/切回工作台/);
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

test('WorkBuddy distinguishes account checks, session verification and an unavailable probe', t => {
  const { normalizeModelsResponse } = require('../web/js/state.js');
  const auth = {account_status:'logged_in', session_status:'unknown', checked_at:1700000000, session_checked_at:null};
  const cat = normalizeModelsResponse({source:'acp', login_agent_id:'wb', login_status:'account_only',
    workbuddy_auth:auth, models:{cached:{}}, auth_methods:[]});
  const client = {agent_id:'wb', client_name:'WorkBuddy', login_status:'account_only', workbuddy_auth:auth};
  const html = showAccounts(t, {clients:[client], modelsByAgent:new Map([['wb', cat]])});
  assert.deepEqual(cat.workbuddy_auth, auth);
  assert.match(html,/会话待验证/);
  assert.match(html,/上次模型目录/);
  assert.match(html,/data-local-check="wb">检查账号/);
  assert.match(html,/data-local-models="wb">验证会话并刷新模型/);
  assert.doesNotMatch(html,/1970|Invalid Date|已通过|可用模型/);
  for (const [login, session, status, outcome] of [
    ['session_rejected','rejected','会话授权被拒','被拒绝'],
    ['temporarily_unavailable','verified','检测暂不可用','已通过'],
    ['logged_in','verified','已登录','已通过'],
  ]) {
    client.login_status = login;
    client.workbuddy_auth = {...auth,session_status:session,session_checked_at:1700000130};
    renderHub();
    const card = document.getElementById('hub-body').innerHTML;
    assert.ok(card.includes('>' + status + '<'));
    assert.ok(card.includes('上次会话验证 · ' + outcome));
    assert.ok(card.includes(new Date(1700000130000).toLocaleString('zh-CN',{hour12:false})));
    if (login !== 'logged_in') assert.doesNotMatch(card,/sync-badge ready|可用模型/);
  }
});

test('WorkBuddy refreshes evidence even when the top-level status is unchanged and never probes sessions on open', async t => {
  const { refreshLoginView, switchHubTab } = require('../web/js/hub.js');
  const { loadSeatModels } = require('../web/js/inspector.js');
  const agent = {id:'wb-auth', name:'Buddy', source_kind:'acp', source_config:{discovered_from:'wb.mjs', command:['node','wb.mjs']}};
  const client = {agent_id:agent.id, client_name:'WorkBuddy', login_status:'temporarily_unavailable',
    workbuddy_auth:{account_status:'unknown', session_status:'unknown', checked_at:1700000001, session_checked_at:null}};
  const latest = {...client, workbuddy_auth:{...client.workbuddy_auth, session_status:'rejected', session_checked_at:1700000011}};
  const cat = {...latest, source:'acp', can_refresh_models:true, catalog_loaded:false, models:[]};
  showAccounts(t,{clients:[client], agents:[agent], modelsByAgent:new Map([[agent.id,client]]),
    activeChatId:'c', inspectorTab:'project', modelsBySeat:new Map(), seatModelSerials:new Map()});
  document.querySelectorAll = () => [];
  t.mock.method(api,'listAccounts',async () => ({clients:[latest], accounts:[]}));
  t.mock.method(api,'getAgentModels',async () => cat);
  t.mock.method(api,'getParticipantModels',async () => cat);
  const calls = [];
  for (const name of ['agentLogin','refreshAgentModels']) t.mock.method(api,name,async () => { calls.push(name); return cat; });
  await refreshLoginView();
  assert.deepEqual(state.modelsByAgent.get(agent.id).workbuddy_auth,latest.workbuddy_auth);
  assert.match(document.getElementById('hub-body').innerHTML,/上次会话验证 · 被拒绝/);
  switchHubTab('agents');
  switchHubTab('accounts');
  await loadSeatModels('c','buddy',{discover:true});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, []);
});

test('WorkBuddy check and verify buttons use separate endpoints and do not log in', async t => {
  const { bindLocalControls } = require('../web/js/hub.js');
  const { toast } = require('../web/js/state.js');
  const aid = 'wb-action';
  const client = {agent_id:aid, client_name:'WorkBuddy', source:'acp', login_status:'session_rejected',
    workbuddy_auth:{account_status:'logged_in', session_status:'rejected'}};
  const catalog = () => ({...client, login_agent_id:aid, auth_methods:[], models:{saved:{}},
    login_error:client.login_status === 'session_rejected' ? '旧会话被拒绝' : null});
  showAccounts(t, {clients:[client]});
  const message = {}, get = document.getElementById;
  document.getElementById = id => id === 'toast' ? message : get(id);
  t.after(() => clearTimeout(toast._t));
  const check = {dataset:{localCheck:aid}}, verify = {dataset:{localModels:aid}};
  bindLocalControls({querySelectorAll:s => ({'[data-local-check]':[check],'[data-local-models]':[verify]})[s] || []});
  t.mock.method(api,'listAccounts',async () => ({accounts:[], clients:[client]}));
  t.mock.method(api,'listAgents',async () => ({agents:[]}));
  t.mock.method(api,'listProviders',async () => ({providers:[]}));
  t.mock.method(api,'getAgentCapabilities',async () => null);
  t.mock.method(api,'getAgentModels',async () => catalog());
  const calls = [];
  t.mock.method(api,'agentLogin',async () => calls.push('login'));
  t.mock.method(api,'checkAgentCli',async id => { calls.push(['check',id]); return {login:client.login_status}; });
  t.mock.method(api,'refreshAgentModels',async id => {
    calls.push(['verify',id]);
    client.login_status = 'logged_in';
    client.workbuddy_auth.session_status = 'verified';
    return catalog();
  });
  await check.onclick();
  assert.deepEqual(calls,[['check',aid]]);
  assert.match(message.textContent,/账号已登录.*会话授权被拒/);
  await verify.onclick();
  assert.deepEqual(calls,[['check',aid],['verify',aid]]);
  assert.match(document.getElementById('hub-body').innerHTML,/上次会话验证 · 已通过/);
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

test('only an account with a published attempt offers to resume login', async t => {
  const agy = {id:'google-quota',client_id:'antigravity',client_name:'Antigravity',status:'logging_in'};
  const cli = {id:'gemini-cli',client_name:'Gemini CLI',status:'logging_in'};
  const login_input = {attempt_id:'demo',status:'waiting'};
  const html = showAccounts(t, {accounts:[agy,cli],runners:[]});
  assert.doesNotMatch(html, /data-resume-login/);
  t.mock.method(api,'listAccounts',async () => ({accounts:[{...agy,login_input},cli],clients:[]}));
  pollPendingLogins();
  await new Promise(resolve => setImmediate(resolve));
  const body = document.getElementById('hub-body');
  assert.equal(body.innerHTML.match(/data-resume-login/g)?.length,1);
  assert.match(body.innerHTML,/继续授权/);
  assert.match(body.innerHTML,/data-acc-login="gemini-cli" disabled/);
  state.accounts[0].status = 'logged_in';
  delete state.accounts[0].login_input;
  renderHub();
  assert.doesNotMatch(body.innerHTML,/data-resume-login/);
});

test('an expanded seat can resume an existing Antigravity login', t => {
  const account = {id:'google-quota',client_name:'Antigravity',runner:'gemini',status:'logging_in'};
  const body = showProject(t, {
    inspectorTab:'seats',expandedSeatId:'writer',accounts:[account],
    chatData:{chat:{id:'c'},participants:[{id:'writer',display_tag:'writer',agent_id:'gemini'}]},
    modelsBySeat:new Map([['c:writer',{models:[],login_account_id:account.id}]]),
  });
  assert.doesNotMatch(body.innerHTML,/data-resume-login/);
  account.login_input = {attempt_id:'demo',status:'waiting'};
  renderInspector();
  assert.match(body.innerHTML,/data-resume-login/);
});

test('each pending login resumes its own attempt; only advertised accounts offer device login', t => {
  const waiting = (id) => ({attempt_id:id,status:'browser',label:id});
  const html = showAccounts(t, {accounts:[
    {id:'work',client_name:'Client A',status:'logging_in',login_input:waiting('attempt-a')},
    {id:'device',client_name:'Client B',status:'needs_login',login_methods:[
      {id:'device',name:'设备码登录'}, {id:'future',name:'其他登录方式'}]},
    {id:'plain',client_name:'Client C',status:'needs_login'},
  ],clients:[{client_name:'ACP',agent_id:'acp',login_status:'logging_in',login_input:waiting('attempt-b')}]});
  assert.match(html,/data-resume-login="attempt-a"/);
  assert.match(html,/data-resume-login="attempt-b"/);
  assert.match(html,/data-acc-login="device" data-login-method="device">设备码登录/);
  assert.match(html,/data-acc-login="device" data-login-method="future">其他登录方式/);
  assert.equal(html.match(/data-login-method=/g).length,2);
  const {normalizeModelsResponse} = require('../web/js/state.js');
  assert.deepEqual(normalizeModelsResponse({login_input:waiting('seat')}).login_input,waiting('seat'));
});

test('native login API sends the chosen method and addresses the selected attempt', async t => {
  const requests = [];
  t.mock.method(global,'fetch',async (path,init) => {
    requests.push([path,init.method,init.body ? JSON.parse(init.body) : null]);
    return {ok:true,json:async () => ({})};
  });
  await api.accountLogin('team');
  await api.accountLogin('team','device');
  await api.loginAttempt('a/b');
  await api.loginAttempt('a/b',{key:'enter'});
  assert.deepEqual(requests,[
    ['/api/accounts/team/login','POST',{}], ['/api/accounts/team/login','POST',{method_id:'device'}],
    ['/api/login-attempts/a%2Fb','GET',null], ['/api/login-attempts/a%2Fb','POST',{key:'enter'}],
  ]);
});

test('login links accept HTTPS and loopback HTTP, without URL credentials', () => {
  const {loginLink} = require('../web/js/login_dialog.js');
  for (const url of ['https://example.test/auth','http://localhost:8000/auth','http://127.0.0.2/auth','http://[::1]/auth'])
    assert.equal(loginLink(url),url);
  for (const url of [null,'//example.test','https://u:p@example.test/','http://localhost.evil/','http://example.test/','javascript:alert(1)','file:///etc/passwd'])
    assert.equal(loginLink(url),'');
});

test('the live prompt preserves typed code, isolates attempts, handles device and terminal input', async t => {
  const {openNativeLoginDialog} = require('../web/js/login_dialog.js');
  const saved = global.document, posts = [];
  const doc = {body:{append(d){ this.dialog = d; }},getElementById(){ return this.body.dialog; }};
  const tick = () => new Promise(resolve => setImmediate(resolve));
  doc.createElement = () => {
    const nodes = new Map();
    return {
      dataset:{}, showModal(){this.open=true;}, close(){this.open=false; this.onclose();},
      setAttribute(){}, removeAttribute(){}, remove(){}, querySelectorAll(){return [];},
      querySelector(selector) {
        if (!nodes.has(selector)) nodes.set(selector,{value:'',focus(){},removeAttribute(key){delete this[key];}});
        return nodes.get(selector);
      },
    };
  };
  global.document = doc;
  t.after(() => { if (doc.body.dialog.open) doc.body.dialog.close(); global.document=saved; });
  let details = {attempt_id:'a',status:'browser',login_url:'https://example.test/oauth'};
  t.mock.method(api,'loginAttempt',async (id,body) => {
    if (!body) return details;
    posts.push([id,body]);
    details = {attempt_id:id,status:body.key ? 'terminal' : body.cancel ? 'cancelling' : 'submitted',menu:['next']};
    return {status:details.status};
  });
  openNativeLoginDialog({attempt_id:'a',label:'First'});
  await tick();
  const first = doc.body.dialog, get = selector => doc.body.dialog.querySelector('#login-' + selector);
  assert.equal(get('link').href,details.login_url);
  assert.ok(get('code').disabled);
  get('manual').onclick();
  get('code').value=' one-time ';
  openNativeLoginDialog({attempt_id:'a'});
  assert.equal(get('code').value,' one-time ');
  const submit = () => first.querySelector('form').onsubmit({preventDefault(){}});
  await Promise.all([submit(),submit()]);
  assert.deepEqual(posts,[['a',{code:'one-time'}]]);
  assert.equal(get('code').value,'');
  assert.equal(get('link').href,undefined);
  details={attempt_id:'b',status:'device',device_code:'XX-YY',login_url:'http://localhost/verify'};
  openNativeLoginDialog({attempt_id:'b'});
  await tick();
  assert.equal(first.open,false);
  assert.equal(get('device-code').textContent,'XX-YY');
  assert.ok(get('code-field').hidden);
  get('close').onclick();
  assert.equal(get('device-code').textContent,'');
  details={attempt_id:'b',status:'terminal',menu:['▶ option','<script>'],login_url:'javascript:foo'};
  openNativeLoginDialog({attempt_id:'b'});
  await tick();
  assert.equal(get('menu').textContent,'▶ option\n<script>');
  assert.equal(get('link').href,undefined);
  get('menu').onkeydown({key:'ArrowDown',preventDefault(){}});
  await tick();
  assert.equal(get('menu').textContent,'next');
  assert.deepEqual(posts[1],['b',{key:'down'}]);
  get('menu').onkeydown({key:'p',preventDefault(){assert.fail();}});
  await get('cancel').onclick();
  assert.deepEqual(posts[2],['b',{cancel:true}]);
  get('close').onclick();
  details = {attempt_id:'a',status:'waiting',login_url:'https://wrong.test/'};
  openNativeLoginDialog({attempt_id:'b'});
  await tick();
  assert.ok(get('cancel').disabled);
  assert.ok(get('code').disabled);
  assert.equal(get('link').href,undefined);
});
