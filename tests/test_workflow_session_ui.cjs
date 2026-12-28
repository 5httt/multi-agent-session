const assert = require('node:assert/strict');
const { test } = require('node:test');
const { workflowOverviewHtml, codeWorkflowOverview, resetWorkflowForChat, loadWorkflowForChat, refreshWorkflowRun } = require('../web/js/workflow_canvas.js');
const { workflowCue, nodeActivity } = require('../web/js/activity_motion.js');

test('动效只沿新通过的实际连线，重绘、查看历史、暂停和换版不重放', () => {
  const edges = ['front','back'].map(target => ({id:target+'-fix', source:'review', target, outcome:'changes_requested'}));
  const first = {id:7, node_id:'review', status:'running'};
  const before = {id:4, revision:2, status:'running', current_entry_id:7, graph:{edges}, entries:[first]};
  const sent = {...first, status:'completed', route_state:'traversed', edge_id:'back-fix'};
  const run = {...before, current_entry_id:8, entries:[sent,{id:8, node_id:'back', status:'running'}]};
  assert.equal(workflowCue(before, run).edge, 'back-fix');
  for (const prior of [null,run,{...before,id:1},{...before,revision:1}]) {
    assert.equal(workflowCue(prior, run), null);
  }
  for (const status of ['stopping','cancelled','waiting_human']) {
    assert.equal(workflowCue(before, {...run,status}), null);
  }
  for (const route_state of ['paused','limited','awaiting_choice','cancelled',null]) {
    assert.equal(workflowCue(before, {...run,entries:[{...sent,route_state},run.entries[1]]}), null);
  }
  assert.equal(workflowCue(before,{...run,entries:[{...sent,edge_id:'front-fix'},run.entries[1]]}),null);
  const end = {...before,status:'completed',entries:[{...sent,edge_id:'pass'}],
    graph:{edges:[{id:'pass',source:'review',target:'end'}],nodes:[{id:'end',kind:'end'}]}};
  assert.equal(workflowCue(before,end).edge,'pass');
  const batched = {...end,entries:[sent,run.entries[1],{...end.entries[0],id:9}],current_entry_id:9};
  assert.equal(workflowCue(before,batched).edge,'pass');
  assert.equal(workflowCue(end,end),null);
});

test('并行只显示新派发的席位，收到合并记录后才汇聚', () => {
  const tasks = ['a','b'].map((participant_id,id) => ({id:id+1,participant_id,status:'running'}));
  const snapshot = (tasks,merge_commit=null) => ({id:1,revision:1,status:'running',current_entry_id:3,
    entries:[{id:3,node_id:'build',mode:'worktree',tasks,merge_commit}]});
  assert.deepEqual(workflowCue(snapshot([]),snapshot(tasks)).split, ['a','b']);
  assert.equal(workflowCue(null,snapshot(tasks)),null);
  assert.deepEqual(workflowCue(null,snapshot(tasks),true).split,['a','b']);
  const done = tasks.map(t => ({...t,status:'succeeded'}));
  assert.equal(workflowCue(snapshot(tasks),snapshot(done)),null);
  assert.deepEqual(workflowCue(snapshot(done),snapshot(done,'abc')).join, ['a','b']);
  assert.deepEqual(workflowCue(snapshot(done),snapshot([...done,{...tasks[0],id:5}])).split,['a']);
  assert.equal(workflowCue(snapshot(done,'abc'),snapshot(done,'abc')),null);
  const stopped = {status:'waiting_human',wait_reason:{code:'user_pause'}};
  assert.equal(nodeActivity(stopped),'paused');
  assert.equal(nodeActivity({...stopped,wait_reason:{code:'human_confirmation'}}),'waiting');
  assert.equal(nodeActivity({...stopped,wait_reason:{severity:'error'}}),'error');
});
const { nativeApprovalHtml, showPausedRunControls } = require('../web/js/state.js');

test('workflow elapsed time uses the delivery boundary and does not wrap after a day', () => {
  const { workflowTimeHtml } = require('../web/js/completion.js');
  assert.equal(workflowTimeHtml(null), '');
  assert.match(workflowTimeHtml({started_ms:1000,finished_ms:1000}), /用时 00:00:00/);
  assert.match(workflowTimeHtml({started_ms:1000,finished_ms:1542000}), /用时 00:25:41/);
  const day = workflowTimeHtml({started_ms:1000,finished_ms:90062999});
  assert.match(day, /用时 25:01:01/);
  assert.doesNotMatch(day, /data-clock-start/);
});

test('完成报告分开显示执行席汇报和终审证据，兼容旧报告和单步直改', () => {
  const { reportHtml } = require('../web/js/completion.js');
  const work = {agent:'pi-2',name:'接口实现',entry_id:42,event_id:123,text:'修正 <b> 导出，3 项通过'};
  const report = {basis:'panel',reviews:[{agent:'gpt',reason:'已复查',evidence:['实测空数据'],remaining:[],unverified:[]}]};
  assert.doesNotMatch(reportHtml(report), /工作汇报/);
  const html = reportHtml({...report,work_reports:[work]});
  assert.match(html, /工作汇报.*接口实现.*@pi-2.*#123.*&lt;b&gt;.*@gpt.*已复查.*实测空数据/s);
  const staged = reportHtml({...report,work_reports:[{...work,stage:1},{...work,stage:2,event_id:456}]});
  assert.match(staged, /第 1 阶段.*#123.*第 2 阶段.*#456/s);
  const direct = reportHtml({basis:'execution',reviews:[],entry_id:42,work_reports:[work],summary:work.text});
  assert.match(direct, /末步没有独立终审.*工作汇报/s);
  assert.equal(direct.split('3 项通过').length, 2);
});

test('stream hides complete and partial peer requests without swallowing the public reply', () => {
  const { cleanStreamText } = require('../web/js/state.js');
  const command = '[[COORDINATE {"action":"list_tasks"}]]';
  assert.equal(cleanStreamText('核对任务\n' + command.slice(0, -4)), '核对任务');
  assert.equal(cleanStreamText('核对任务\n' + command + '\n已确认'), '核对任务\n\n已确认');
});

test('a workflow supplement changes from pending to delivered on the first public request containing it', () => {
  const { supplementDeliveryIndex } = require('../web/js/state.js');
  const event = {id:42, event_type:'user_interjection'};
  const run = {supplement_ids:[42], invoked_ms:100, visibility:'public'};
  const status = runs => supplementDeliveryIndex(runs, [], null, true)(event);
  assert.equal(status([]), 'pending');
  assert.equal(status([{...run, invoked_ms:null}]), 'pending');
  assert.equal(status([{...run, visibility:'private'}]), 'pending');
  assert.equal(status([run]), 'delivered');
  assert.equal(supplementDeliveryIndex([run], [], null, false)(event), 'delivered');
});

test('only the affected dispatch shows the current stop in its code pane', t => {
  const {state} = require('../web/js/state.js');
  const {renderSplitPaneHtml} = require('../web/js/code_view.js');
  const previous = {stageActions:state.stageActions,chatData:state.chatData};
  t.after(() => Object.assign(state,previous));
  const run = {id:332, workflow_entry_id:40, role:'review', actor:'gpt', status:'failed', error:'raw error'};
  state.chatData = {chat:{phase:'paused'},runs:[run],participants:[]};
  const render = () => renderSplitPaneHtml('gpt', [run], [], new Map());
  state.stageActions = {workflow_status:'waiting_human', wait_reason:{
    code:'codex_busy', label:'Codex 会话被占用', severity:'error', task_id:332,
    seat:'gpt', message:'该席位本轮请求尚未发送。', action:'释放后点「继续」。', detail:'active writer',
  }};
  assert.match(render(), /pane-status-chip[^>]*>\s*Codex 会话被占用/);
  assert.match(render(), /该席位本轮请求尚未发送。.*释放后点「继续」。/);
  run.id = 331;
  assert.doesNotMatch(render(), /Codex 会话被占用/);
  assert.match(render(), /raw error/);
});

test('the code pane offers the active review destinations and removes them after rework begins', () => {
  const {state} = require('../web/js/state.js');
  const {renderSplitPaneHtml} = require('../web/js/code_view.js');
  const old = state.chatData;
  const review = {id:42, role:'review', actor:'gpt', status:'failed', review_action_required:1};
  const render = () => renderSplitPaneHtml('gpt', [review], [], new Map());
  try {
    state.chatData = {chat:{phase:'paused',review_decision:{run_id:42,
      actions:[{command:'继续修改',label:'修改前端'}]}}, runs:[review], participants:[]};
    assert.match(render(), /data-review-run="42">修改前端/);
    state.chatData.chat = {phase:'frontend',review_decision:null};
    assert.doesNotMatch(render(), /data-review-command/);
  } finally { state.chatData = old; }
});

test('old backends and frontend integrity failures keep the paused room recovery controls', () => {
  const failedReview = { id:284, role:'review', status:'failed', review_action_required:1 };
  const paused = {phase:'paused'};
  assert.equal(showPausedRunControls(paused, failedReview), true);
  assert.equal(showPausedRunControls({...paused, review_decision:null}, failedReview), false);
  assert.equal(showPausedRunControls({...paused, review_decision:{run_id:284}}, failedReview), false);
  assert.equal(showPausedRunControls({...paused, review_decision:null}, {...failedReview, role:'frontend'}), true);
  assert.equal(showPausedRunControls({phase:'frontend'}, failedReview), false);
});

test('only the current returned review offers its server-supplied destinations in chat', () => {
  const { state, runActions, reviewDecisionButtonsHtml, pendingSupplementLabel } = require('../web/js/state.js');
  const previous = state.chatData;
  const old = {id: 270, role:'review', status:'failed', review_action_required:1};
  const review = {...old, id:284};
  const decision = {run_id:284, actions:[
    {command:'继续修改', label:'修改前端'}, {command:'重新讨论', label:'重新讨论'},
  ]};
  try {
    state.chatData = {chat:{phase:'paused', review_decision:decision}, runs:[old, review]};
    assert.equal(pendingSupplementLabel(state.chatData.chat.review_decision), '补充已保存，等待处理审查意见');
    assert.equal(reviewDecisionButtonsHtml(runActions(old).reviewDecision), '');
    const html = reviewDecisionButtonsHtml(runActions(review).reviewDecision);
    assert.match(html, /data-review-command="继续修改" data-review-run="284">修改前端</);
    assert.match(html, /data-review-command="重新讨论" data-review-run="284">重新讨论</);
    assert.equal(runActions(review).retry, false);
    state.chatData.chat = {phase:'frontend', review_decision:null};
    assert.equal(pendingSupplementLabel(state.chatData.chat.review_decision), '补充已保存，待带入下一次请求');
    assert.equal(reviewDecisionButtonsHtml(runActions(review).reviewDecision), '');
    const authFailure = {...review, id:285, review_action_required:0};
    state.chatData.chat = {phase:'paused', review_decision:null};
    state.chatData.runs.push(authFailure);
    assert.equal(runActions(authFailure).retry, true);
    assert.equal(reviewDecisionButtonsHtml(runActions(authFailure).reviewDecision), '');
  } finally { state.chatData = previous; }
});

test('stage cards survive draft and module saves, including seats inherited from a module', () => {
  const {ensureEditableSeatOverrides, sanitizeGraphForApi, buildModulePayloadFromNode} = require('../web/js/workflow_canvas.js');
  const mod = {id:'rev', agents:['gpt','qa'], mode:'review_panel', agent_overrides:{
    gpt:{task:'check interface',role_card:'reviewer'},qa:{role_card:'tester'}}};
  const modules = new Map([['rev',mod]]);
  const node = {id:'check',module:'rev'};
  const overrides = ensureEditableSeatOverrides(node,modules);
  assert.equal(overrides.qa.role_card,'tester');
  delete overrides.gpt.role_card;
  const expected = {gpt:{task:'check interface'},qa:{role_card:'tester'}};
  assert.deepEqual(sanitizeGraphForApi({nodes:[node],edges:[]}).nodes[0].agent_overrides, expected);
  assert.deepEqual(buildModulePayloadFromNode(node,modules,'Audit',{includeSeats:true}).agent_overrides, expected);
  assert.equal(mod.agent_overrides.gpt.role_card,'reviewer');
});

test('code overview renders the frozen steps, actual seats and review loop', () => {
  const graph = {nodes: [
    {id:'start',kind:'start'}, {id:'build',module:'implement'}, {id:'review'}, {id:'end',kind:'end'}
  ], edges: [
    {id:'first',source:'start',target:'build',outcome:'next'},
    {id:'verify',source:'build',target:'review',outcome:'completed'},
    {id:'again',source:'review',target:'build',outcome:'changes_requested',max_loops:2},
    {id:'finish',source:'review',target:'end',outcome:'approved'}
  ]};
  const run = {graph, nodes:{build:{name:'实现本题',mode:'single',agents:['gpt-2']},
    review:{name:'两席签字',mode:'review_panel',agents:['gpt-2','gemini']}},
    status:'running',current_entry_id:7,entries:[{id:7,node_id:'build'}]};
  const html = workflowOverviewHtml(run);
  for (const label of ['实现本题','两席签字','gpt-2','gemini','again','打回修改','is-active-run','actor-badge']) assert.ok(html.includes(label),label);
  assert.equal((html.match(/class="wf-running-spinner"/g)||[]).length,1);
  assert.match(workflowOverviewHtml({...run,loop_counts:{again:1}}),/1\/2/);
  const unlimited = {...graph, edges:graph.edges.map(e=>({...e,max_loops:null}))};
  assert.doesNotMatch(workflowOverviewHtml({...run,graph:unlimited}),/≤2|\/2\)/);
  for (const status of ['waiting_human','stopping','completed']) {
    assert.doesNotMatch(workflowOverviewHtml({...run,status}),/class="wf-running-spinner"/);
  }
  assert.doesNotMatch(html,/定向写入|后端写入|@claude/);
  assert.ok(graph.nodes.every(n=> !n.position), 'rendering must leave the graph intact');
});

test('running offers only pause; restart becomes available after the worker stops', async () => {
  const {workflowPlaybackHtml} = await import('../web/js/workflow_canvas.js');
  const controls = (status, mode='single') => workflowPlaybackHtml({id:9,current_entry_id:5,status,
    entries:[{id:5,node_id:'work'}],nodes:{work:{mode}}});
  const actions = html => [...html.matchAll(/data-wf-play="([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(actions(controls('running')), ['pause']);
  assert.doesNotMatch(controls('running'), /data-wf-followup/);
  assert.match(controls('stopping'), /disabled/);
  assert.deepEqual(actions(controls('stopping')), []);
  assert.deepEqual(actions(controls('waiting_human')), ['resume','restart']);
  assert.deepEqual(actions(controls('waiting_human','human')), ['restart']);
  for (const [mode, label] of [['current','继续当前块'], ['smart','智能接续'], ['node','指定块继续']]) {
    const button = controls('completed').split('</button>').find(s => s.includes(`data-wf-followup="${mode}"`));
    assert.ok(button?.includes(label), mode);
    assert.match(button, /data-flow-id="9" data-flow-entry="5"/);
  }
  assert.deepEqual(actions(controls('completed')), ['restart']);
  const selecting = status => workflowPlaybackHtml({id:9, current_entry_id:5, status:'completed',
    smart_followup:{id:81,participant_id:'gpt',status}});
  for (const status of ['queued','running','stopping']) {
    assert.match(selecting(status), /@gpt/);
    assert.doesNotMatch(selecting(status), /data-wf-followup|data-wf-play/);
  }
  assert.match(selecting('running'), /data-stop-selection="81"/);
  assert.match(selecting('stopping'), /正在停止/);
  assert.deepEqual(actions(controls('cancelled')), ['restart']);
  assert.doesNotMatch(workflowPlaybackHtml({id:9,status:'completed',current_entry_id:null}), /data-wf-followup/);
  const {state} = require('../web/js/state.js');
  state.pendingSend.add(state.activeChatId);
  try {
    assert.equal(controls('completed'), '', 'a submitted followup invalidates the old restart button');
  } finally {
    state.pendingSend.delete(state.activeChatId);
  }
});

test('人工选线的空审查记录不抹掉下一轮审查席位，也不伪造历史派发', () => {
  const {workflowNodes} = require('../web/js/workflow_canvas.js');
  const graph = {nodes:[{id:'review',module:'review',agents:['gpt']},{id:'build',module:'implement'}],edges:[]};
  const skipped = {id:55,node_id:'review',status:'completed',route_actor:'user',members:[],task_id:null};
  const run = {graph,revision:6,status:'running',current_entry_id:65,nodes:{
    review:{mode:'review_panel',agents:['gpt'],route_agent:'gemini',exclude_previous_writer:true},
    build:{mode:'worktree',agents:['gpt','gemini']},
  },entries:[{id:24,node_id:'review',members:['backup']},skipped,{id:65,node_id:'build',members:['gpt','gemini']}]};
  assert.deepEqual(workflowNodes(graph,run)[0].agents, ['gpt']);
  assert.doesNotMatch(workflowOverviewHtml(run), /待选席位/);
  assert.deepEqual(skipped.members, []);
  run.entries.push({node_id:'review',members:[],resume_members:['gemini']});
  assert.deepEqual(workflowNodes(graph,run)[0].agents, ['gemini']);
  run.entries.push({node_id:'review',members:['backup']});
  assert.deepEqual(workflowNodes(graph,run)[0].agents, ['backup']);
  run.nodes.review.agents = [];
  run.entries.push({node_id:'review',members:[]});
  assert.match(workflowOverviewHtml(run), /待选席位/);
});

test('a running block shows the actual substitute and leaves the saved assignment intact', () => {
  const {workflowNodes} = require('../web/js/workflow_canvas.js');
  const graph = {nodes:[{id:'build',module:'implement'}]};
  const run = {nodes:{build:{name:'实现',agents:['writer'],mode:'single'}},
    entries:[{id:1,node_id:'build',members:['writer']},{id:2,node_id:'build',members:['backup']}]};
  assert.deepEqual(workflowNodes(graph,run)[0].agents, ['backup']);
  assert.deepEqual(run.nodes.build.agents, ['writer']);
  run.revision = 4;
  for (const entry of run.entries) entry.revision = 3;
  assert.deepEqual(workflowNodes(graph,run)[0].agents, ['writer']);
});

test('the workflow badge must not announce a completed delivery as running', t => {
  const {state} = require('../web/js/state.js');
  const {updateWorkflowModeBadge} = require('../web/js/workflow_canvas.js');
  const previous = {...state}, savedDocument = global.document;
  t.after(() => { Object.assign(state,previous); global.document = savedDocument; });
  const badge = {};
  global.document = {getElementById:()=>badge};
  state.activeChatId = 'completed';
  state.chatData = {chat:{phase:'done'}};
  state.stageActions = {phase:'done',workflow_status:'completed'};
  updateWorkflowModeBadge();
  assert.equal(badge.hidden, true);
});

test('a reassigned seat uses the attached client icon even when its seat ID is a built-in name', () => {
  const { seatVisual, state } = require('../web/js/state.js');
  const seat = {id:'gpt',agent_id:'reviewer',display_tag:'复核'};
  const agents = [{id:'reviewer',runner:'gemini',source_kind:'local_profile'}];
  assert.equal(seatVisual(seat,agents).tone,'gemini');
  assert.equal(seatVisual('gpt',agents).tone,'gpt');
  const previous = state.chatData;
  try {
    state.chatData = {participants:[{id:'gpt',agent_id:'gpt',project_agent_id:'wb',display_tag:'WorkBuddy'}]};
    const visual = seatVisual('gpt',[{id:'wb',runner:'acp',name:'WorkBuddy',source_kind:'acp'}]);
    assert.equal(visual.initial,'W');
    assert.equal(visual.svg,null);
  } finally { state.chatData = previous; }
});

test('native login controls use the methods advertised by each registered agent', () => {
  const { localLoginControls } = require('../web/js/hub.js');
  const { normalizeModelsResponse } = require('../web/js/state.js');
  const catalog = normalizeModelsResponse({
    agent_id:'registered-agent', login_agent_id:'registered-agent', catalog_loaded:true, can_refresh_models:true,
    auth_methods:[{id:'personal',name:'Personal account'},{id:'org',name:'Organization'}],
    model_options:[{id:'balanced-model',name:'Balanced',efforts:['auto','low','high']}],
  });
  assert.equal(catalog.models[0].id,'balanced-model');
  assert.equal(catalog.models[0].name,'Balanced');
  assert.deepEqual(catalog.models[0].efforts,['auto','low','high']);
  const controls = localLoginControls(catalog);
  assert.match(controls,/data-local-auth="registered-agent"/);
  assert.match(controls,/<option value="personal">Personal account/);
  assert.match(controls,/<option value="org">Organization/);
  assert.match(localLoginControls({...catalog, login_status:'logging_in'}),/data-local-login disabled/);
  assert.equal(localLoginControls({...catalog, auth_methods:[]}), '');
});

test('account view shows dispatch failures and ignores an older status response', async (t) => {
  const { refreshLoginView } = require('../web/js/hub.js');
  const { state } = require('../web/js/state.js');
  const { api } = require('../web/js/api.js');
  const previous = Object.fromEntries(['view','hubTab','accounts','clients','modelsByAgent'].map(k => [k,state[k]]));
  const previousDocument = global.document;
  t.after(() => { Object.assign(state, previous); global.document = previousDocument; });
  global.document = {getElementById: () => null};
  Object.assign(state,{view:'hub',hubTab:'accounts',accounts:[],clients:[],modelsByAgent:new Map()});
  const client = status => ({accounts:[], clients:[{agent_id:'custom',login_status:status}]});
  let resolveOld;
  const old = new Promise(resolve => { resolveOld = resolve; });
  t.mock.method(api,'listAccounts',async () => client('needs_login')).mock.mockImplementationOnce(() => old);
  t.mock.method(api,'getAgentModels',async () => ({agent_id:'custom',login_status:'needs_login',models:{}}));
  t.mock.method(api,'getAgentCapabilities',async () => null);
  const first = refreshLoginView();
  await refreshLoginView();
  resolveOld(client('available'));
  await first;
  assert.equal(state.clients[0].login_status,'needs_login');
  assert.equal(state.modelsByAgent.get('custom').login_status,'needs_login');
});

test('native approval cards open settings for the requesting seat separately from answering', () => {
  const event = {id:123,author_id:'gpt-2',actor:'gpt',native_approval:{detail:'Read',options:['允许本次','取消']}};
  for (const answer of [null,{text:'1'}]) {
    const html = nativeApprovalHtml(event,answer,'running');
    assert.match(html,/data-seat-permissions="gpt-2"/);
    assert.equal(html.includes('data-native-choice'),!answer);
  }
});

test('overview follows this chat’s active run even while the editor inspects history; classic chats retain their pipeline', async t => {
  const { api } = require('../web/js/api.js');
  const { state } = require('../web/js/state.js');
  const previous = { activeChatId:state.activeChatId, chatData:state.chatData, workspaceMode:state.workspaceMode };
  t.after(() => { resetWorkflowForChat(null); Object.assign(state, previous); delete global.document; });
  global.document = {getElementById: () => null};
  const make = (id, status) => ({id, status, graph:{name:'run '+id,nodes:[{id:'a'}],edges:[]}, entries:[]});
  const history = make(6,'completed'), live = make(9,'running');
  const draft = {revision:5, graph:{name:'newer draft',nodes:[{id:'n'}],edges:[]}};
  for (const method of ['listWorkflowModules','listWorkflows']) t.mock.method(api,method,async()=>({}));
  t.mock.method(api,'getWorkflowDraft',async cid => cid==='custom' ? draft : {});
  t.mock.method(api,'listWorkflowRuns',async cid => ({runs:cid==='custom' ? [live,history] : []}));
  t.mock.method(api,'getWorkflowRun',async (cid,id) => id===9 ? live : history);
  state.workspaceMode='code'; state.activeChatId='custom';
  state.chatData={chat:{phase:'workflow'},runs:[]};
  resetWorkflowForChat('custom');
  await loadWorkflowForChat('custom');
  await refreshWorkflowRun('custom',6);
  assert.equal(codeWorkflowOverview().graph.name,'run 9');
  state.activeChatId='classic';state.chatData={chat:{phase:'intake'},runs:[]};
  resetWorkflowForChat('classic');
  await loadWorkflowForChat('classic');
  assert.equal(codeWorkflowOverview(),null);
});

test('chat and execution cards use the recorded step name and preserve the classic role', () => {
  const { runLabel } = require('../web/js/state.js');
  assert.equal(runLabel({role:'review',workflow_entry_id:4,workflow_node_name:'讨论方案'}),'讨论方案');
  assert.equal(runLabel({role:'review',workflow_entry_id:4}), '工作流步骤');
  assert.equal(runLabel({role:'review'}), '代码审查');
});

test('a selected run shows its own public process including user decisions and interrupted output', t => {
  const { renderSplitPaneHtml } = require('../web/js/code_view.js');
  const runs = [{id:143,participant_id:'gpt',workflow_entry_id:8,workflow_node_name:'代码实现',role:'single',status:'interrupted'}];
  const { state } = require('../web/js/state.js');
  const previous = state.chatData;
  t.after(() => { state.chatData = previous; });
  state.chatData = {chat:{phase:'workflow'},runs,participants:[]};
  const row = (id,kind,event_type,text,extra={}) => ({id,run_id:143,actor:'gpt',kind,event_type,text,visibility:'public',...extra});
  const events = [
    row(11,'delta','delta','正在核对模块'),
    row(12,'tool','workflow_tool','read_file · DONE',{tool_receipt:{name:'read_file',status:'DONE',paths:['src/demo.js']}}),
    row(13,'message','native_approval','读项目目录？'), row(14,'control','native_approval_answer','1',{actor:'user',refs:[13]}),
    row(15,'message','native_approval','读配置？',{native_approval:{detail:'读配置？',options:['允许','取消']}}),
    row(16,'tool','tool','PRIVATE_TRACE',{visibility:'private'}),
    row(17,'tool','tool','OTHER_RUN',{run_id:144}), row(18,'delta','reasoning_delta','INTERNAL_TEXT'),
  ];
  const html = renderSplitPaneHtml('gpt',runs,events,new Map());
  assert.match(html,/代码实现/);
  assert.match(html,/执行过程/);
  assert.ok(html.includes('src/demo.js'));
  assert.match(html,/已答复/);
  assert.match(html,/已失效/);
  assert.match(html,/正在核对模块/);
  assert.doesNotMatch(html,/PRIVATE_TRACE|OTHER_RUN|INTERNAL_TEXT/);
  runs[0].status='running';
  const live = renderSplitPaneHtml('gpt',runs,events,new Map());
  assert.match(live,/等待你确认/);
  assert.match(live,/>当前想法</);
  assert.doesNotMatch(live,/实时流式|Agent 实时输出/);
  assert.match(live,/data-jump-msg="15"/);
});

test('visible code panes index only the selected public run and keep seat order', t => {
  const {renderSplitPaneHtml, renderSplitPanesHtml} = require('../web/js/code_view.js');
  const {state} = require('../web/js/state.js');
  const previous = state.chatData;
  t.after(() => { state.chatData = previous; });
  const runs = [
    {id:1, actor:'gpt', role:'single', status:'succeeded'},
    {id:2, actor:'gpt', participant_id:'qa', role:'review', status:'running'},
    {id:3, actor:'gpt', role:'single', status:'running'},
    {id:4, actor:'gpt', role:'direct', status:'running', visibility:'private'},
  ];
  state.chatData = {chat:{phase:'workflow'}, runs, participants:[]};
  const events = runs.map(r => ({id:r.id, run_id:r.id, actor:r.actor, kind:'delta', text:'pane-result-' + r.id}));
  const ids = ['qa', 'gpt', 'claude'], names = new Map();
  const html = renderSplitPanesHtml(ids, runs, events, names);
  assert.equal(html, ids.map(id => renderSplitPaneHtml(id, runs, events, names)).join(''));
  assert.match(html, /pane-result-2[\s\S]*pane-result-3/);
  assert.doesNotMatch(html, /pane-result-[14]/);
});

test('worker activity interleaves public messages with the exact calls, and combines their status updates', () => {
  const { workerSteps, workerStepsHtml } = require('../web/js/worker_activity.js');
  const row = (id,kind,text,extra={}) => ({id,run_id:43,actor:'gpt',kind,event_type:kind,text,...extra});
  const events = [row(1,'delta','先核对'),row(2,'delta','目录。'),
    row(3,'tool','',{event_type:'workflow_tool',tool_receipt:{call_id:'a',name:'commandExecution',status:'started',paths:[]}}),
    row(4,'tool','',{tool_receipt:{call_id:'a',name:'command_execution',command:'ls <src>',status:'调用',paths:[]}}),
    row(5,'tool','',{tool_receipt:{call_id:'b',name:'Read',paths:['README.md'],status:'调用'}}),
    row(6,'tool','',{tool_receipt:{call_id:'b',name:'Read',status:'返回',paths:[]}}),
    row(7,'tool','',{tool_receipt:{call_id:'a',name:'command_execution',status:'completed',exit_code:0,output:'<script>stdout</script>',paths:[]}}),
    row(8,'reasoning_delta','HIDDEN'),row(9,'delta','现在跑测试。'),
    row(10,'tool','OTHER_SEAT',{run_id:44}),row(11,'delta','PRIVATE',{visibility:'private'})];
  const steps = workerSteps(events,43);
  assert.deepEqual(steps.map(s=>s.kind),['text','tool','tool','text']);
  assert.equal(steps[1].receipt.exit_code,0);
  assert.deepEqual(steps[2].receipt.paths,['README.md']);
  const html=workerStepsHtml(steps,43);
  assert.ok(html.indexOf('先核对目录。')<html.indexOf('ls &lt;src&gt;')&&html.indexOf('README.md')<html.indexOf('现在跑测试。'));
  assert.match(html,/command_execution/);
  assert.match(html,/退出码/);
  assert.match(html,/&lt;script&gt;stdout&lt;\/script&gt;/);
  assert.doesNotMatch(html,/<script>|HIDDEN|OTHER_SEAT|PRIVATE/);
  assert.equal((html.match(/data-worker-call=/g)||[]).length,2);
});

const { chatTimelineEvents } = require('../web/js/state.js');

test('only a repeated command receipt is folded, not a separate system notice', () => {
  const rows = [
    {id:1,kind:'control',text:'只讨论'},
    {id:2,kind:'system',event_type:'control',text:'只讨论'},
    {id:3,kind:'control',text:'恢复自动开发'},
    {id:4,kind:'system',event_type:'control',text:'需要明确确认'},
    {id:5,kind:'system',event_type:'control',text:'只讨论'},
  ];
  assert.deepEqual(chatTimelineEvents(rows, []).map(e => e.id), [1,3,4,5]);
});

test('workflow bookkeeping stays off the chat timeline, including saved events from older servers', () => {
  const row = (id, kind, event_type, text, run_id = null) => ({ id, kind, event_type, text, run_id });
  const events = [
    row(1, 'progress', 'workflow_status', '已锁定草稿'),
    row(2, 'progress', 'member_status', '已派发工作流步骤「讨论方案」', 12),
    row(3, 'tool', 'tool', 'other · pending', 12),
    row(4, 'message', 'workflow_result', '我的方案', 12),
    row(5, 'message', 'native_approval', 'Allow / Deny', 12),
    row(6, 'progress', 'workflow_status', '人工选择出口'),
    row(7, 'error', 'member_status', '登录失败', 12),
    row(8, 'tool', 'tool', '普通群聊回执', 13),
    row(9, 'message', 'agent_question', '需要你决定', 12),
    row(10, 'user', 'user', '补充'),
    row(11, 'tool', 'workflow_tool', 'Read', 14),
    row(12, 'tool', 'tool', 'Read · pending', 14),
    row(13, 'review_read', 'review_read', 'src/file', 13),
    row(14, 'progress', 'member_status', '已派发 direct', 16),
  ];
  assert.deepEqual(chatTimelineEvents(events, []).map(e => e.id), [4, 5, 7, 8, 9, 10]);
  assert.deepEqual(chatTimelineEvents([row(13,'tool','tool','pending',15)], [{id:15,workflow_entry_id:2}]), []);
});
