const { test } = require('node:test');
const assert = require('node:assert/strict');
const {
  addWorkflowOutput, removeWorkflowOutput, connectWorkflowEdge, resolveDisplayNode, applyWorkflowModule,
  syncNodeModeAndEdges, buildModulePayloadFromNode, sanitizeGraphForApi, computeEdgeGeometry, edgeLayout, autoLayoutGraph,
  workflowRouteChoices, workflowOverviewHtml, workflowPlaybackHtml, workflowRouteRecommendations, moduleSeats, toggleModuleSeat,
  workflowRouteCount, routeSeatOptions,
} = require('../web/js/workflow_canvas.js');

function setup() {
  const modules = new Map([['review', {
    mode: 'review_panel', outputs: ['approved', 'changes_requested'],
    output_conditions: {approved: '验收通过'}, agents: ['a', 'b'],
  }]]);
  const raw = { id: 'r', module: 'review', route_policy: 'designated', route_agent: 'b' };
  const graph = {
    nodes: [raw, {id:'front'}, {id:'back'}, {id:'end', kind:'end'}],
    edges: [{ id: 'back-fix', source:'r', outcome:'changes_requested', target:'back', condition:'接口有问题' }],
  };
  return { graph, raw, modules };
}

test('多去向默认审查人选线，外部审查席位可独立保存，人工门仍由用户处理', () => {
  const {modules} = setup();
  const raw = {id:'r', module:'review', agents:['a']};
  assert.equal(resolveDisplayNode(raw, modules).route_policy, 'reviewer');
  raw.route_agent = 'outside';
  const saved = buildModulePayloadFromNode(raw, modules, '复核', {includeSeats:true});
  assert.equal(saved.route_policy, 'reviewer');
  assert.equal(saved.route_agent, 'outside');
  assert.deepEqual(saved.agents, ['a']);
  assert.equal(buildModulePayloadFromNode(raw, modules, '复核').route_agent, undefined);
  const gate = resolveDisplayNode({...raw, mode:'human'}, modules);
  assert.equal(gate.route_policy, 'manual');
  assert.equal(gate.route_agent, undefined);
});

test('选线随块内顺序变化，支持指定群内其他人和清除步骤库继承，默认不写死席位', () => {
  const {modules} = setup();
  modules.get('review').route_agent = 'outside';
  const raw = {id:'r', module:'review', agents:['pi-2','gpt']};
  const options = () => routeSeatOptions(resolveDisplayNode(raw, modules), ['gpt','pi-2','outside']);
  assert.match(options(), /value="outside" selected/);
  raw.route_agent = null;
  assert.match(options(), /value="">本块第一席 · @pi-2/);
  raw.agents.reverse();
  assert.match(options(), /value="">本块第一席 · @gpt/);
  assert.doesNotMatch(options(), /selected/);
  assert.equal(sanitizeGraphForApi({nodes:[raw]}).nodes[0].route_agent, null);
  raw.agents = [];
  assert.match(options(), /待选席位/);
  assert.equal(modules.get('review').route_agent, 'outside');
});

test('流程面板和画布都按实际去向计数，排除讨论轮次上限并保留无连线的暂停出口', () => {
  const node = {id:'d', mode:'round_robin', outputs:['consensus', 'round_limit']};
  const graph = {edges:[{source:'d', outcome:'consensus', target:'a'}]};
  assert.equal(workflowRouteCount(node,graph), 1);
  graph.edges.push({source:'d',outcome:'consensus',target:'b'});
  assert.equal(workflowRouteCount(node,graph), 2);
  node.outputs.push('pause');
  assert.equal(workflowRouteCount(node,graph), 3);
});

test('审查出口支持中文名与条件，可复用、可显式清除继承条件，保留内置出口', () => {
  const { graph, raw, modules } = setup();
  const out = addWorkflowOutput(raw, modules, '前端返工', '  样式问题  ');
  assert.equal(out, 'branch');
  assert.deepEqual(raw.outputs, ['approved','changes_requested','branch']);
  assert.throws(() => addWorkflowOutput(raw, modules, ' 前端返工 ', '重复'));
  assert.throws(() => addWorkflowOutput(raw, modules, '   ', '空名'));
  const mod = buildModulePayloadFromNode(raw, modules, '审查', {includeSeats:true});
  assert.equal(mod.output_labels.branch, '前端返工');
  assert.deepEqual(mod.output_conditions, { approved: '验收通过', branch:'样式问题' });
  assert.equal(mod.route_policy, 'designated');
  assert.equal(mod.route_agent, 'b');
  assert.equal(buildModulePayloadFromNode(raw, modules, '审查').route_policy, 'auto');
  assert.throws(() => removeWorkflowOutput(graph, raw, modules, 'approved'));
  raw.output_conditions = {};
  assert.deepEqual(resolveDisplayNode(sanitizeGraphForApi(graph).nodes[0], modules).output_conditions, {});
  assert.deepEqual(modules.get('review').output_conditions, {approved:'验收通过'});
});

test('同一出口增加目标、定向改接、修改出口和删除均保留其他连线', () => {
  const { graph, raw, modules } = setup();
  const opts = { sourceId:'r', outcome:'changes_requested', targetId:'front' };
  const front = connectWorkflowEdge(graph, opts, modules);
  assert.deepEqual(graph.edges.map(e => e.target), ['back', 'front']);
  assert.throws(() => connectWorkflowEdge(graph, opts, modules));
  assert.throws(() => connectWorkflowEdge(graph, {...opts, targetId:null}, modules));
  assert.throws(() => connectWorkflowEdge(graph, {...opts, replaceId:'back-fix'}, modules));
  assert.equal(graph.edges[0].target, 'back');
  connectWorkflowEdge(graph, {...opts, replaceId:front.id, targetId:'end'}, modules);
  assert.deepEqual(graph.edges.map(e => e.target), ['back', 'end']);
  const extra = addWorkflowOutput(raw, modules, '前端返工', '样式问题');
  connectWorkflowEdge(graph, {...opts, replaceId:front.id, outcome:extra}, modules);
  assert.equal(graph.edges.length, 2);
  removeWorkflowOutput(graph, raw, modules, extra);
  assert.deepEqual(graph.edges.map(e => e.id), ['back-fix']);
  assert.equal(graph.edges[0].condition, '接口有问题');
  assert.deepEqual(raw.output_conditions, {approved: '验收通过'});
});

test('切换模式保留额外出口和同出口多条线，旧单线没有 outcome 视作 completed', () => {
  const { graph, raw, modules } = setup();
  addWorkflowOutput(raw, modules, '再检查', '不确定');
  graph.edges = [{id:'one', source:'r', outcome:'approved', target:'front'}, {id:'two', source:'r', outcome:'approved', target:'back'}];
  for (const mode of ['worktree','round_robin','review_panel','single']) {
    syncNodeModeAndEdges(graph, raw, mode, modules);
    assert.deepEqual(graph.edges.map(e => e.target), ['front','back']);
    assert.equal(buildModulePayloadFromNode(raw, modules, '任务').output_conditions.branch, '不确定');
  }
  assert.equal(raw.route_policy, 'designated');
  assert.equal(raw.route_agent, 'b');
  delete graph.edges[0].outcome;
  assert.throws(() => connectWorkflowEdge(graph, {sourceId:'r', outcome:'completed', targetId:'front'}, modules));
});

test('多出口分开布线，阶段推进、暂停、返修和讨论回流互不遮挡', () => {
  const nodes = [['start',30,170],['build',500,150],['check',850,150],['talk',1200,355],['end',1280,85]]
    .map(([id,x,y]) => ({id,kind:['start','end'].includes(id)?id:'step',position:{x,y}}));
  const edges = [
    {id:'start', source:'start',target:'build'}, {id:'main',source:'build',target:'check'},
    {id:'ok',source:'check',target:'end'},
    {id:'fix',source:'check',target:'build',loop:true,source_handle:'bottom',target_handle:'bottom'},
    {id:'clarify',source:'check',target:'talk',loop:true,source_handle:'bottom',target_handle:'bottom'},
    {id:'more',source:'check',target:'build',loop:true,source_handle:'top',target_handle:'top'},
    {id:'next',source:'check',target:'talk',loop:true,source_handle:'right',target_handle:'left'},
    {id:'ask',source:'check',target:null,source_handle:'top'},
    {id:'return',source:'talk',target:'build',source_handle:'left',target_handle:'bottom'},
  ];
  const original = structuredClone({nodes,edges});
  const {geometry} = edgeLayout(nodes,edges);
  assert.deepEqual({nodes,edges},original);
  const paths = Object.fromEntries(edges.map(e=>[e.id,geometry.get(e)]));
  const starts = edges.filter(e=>e.source==='check').map(e=>geometry.get(e).points[0]);
  assert.equal(new Set(starts.map(p=>p.x+','+p.y)).size,starts.length);
  assert.ok(paths.more.my < 150 && paths.fix.my > 242);
  assert.ok(paths.ask.mx > paths.more.points[0].x);
  assert.ok(paths.return.my > paths.clarify.my + 24);
  assert.ok(paths.clarify.my > paths.next.my + 24);
  assert.match(paths.fix.d,/ Q /);
  const manual = {...edges[3],waypoints:[{x:815,y:308}]};
  assert.equal(edgeLayout(nodes, [...edges,manual]).geometry.get(manual).d,
    computeEdgeGeometry(nodes[2],nodes[1],manual).d);
  autoLayoutGraph({nodes,edges},{clearWaypoints:true});
  assert.ok(nodes[3].position.y > nodes[2].position.y + 120);
  assert.ok(nodes[4].position.x > nodes[2].position.x);
});

test('同向回环有不同曲线与标签位置', () => {
  const src = {id:'r', position:{x:400,y:0}};
  const dst = {id:'d', position:{x:0,y:250}};
  const edges = ['a','b'].map(id => ({id,source:'r',target:'d',source_handle:'bottom',target_handle:'top',loop:true}));
  const [a,b] = edges.map(edge => computeEdgeGeometry(src,dst,edge,edges));
  assert.notEqual(a.d,b.d);
  assert.ok(Math.hypot(a.mx-b.mx,a.my-b.my)>22);
});

test('阶段通过按连线区分实现和讨论，保留人工暂停且不标成返工', () => {
  const { graph, raw, modules } = setup();
  raw.outputs = ['approved','stage_passed','changes_requested','design_conflict','needs_human'];
  graph.edges.push(
    {id:'next_stage',source:'r',outcome:'stage_passed',target:'front',loop:true},
    {id:'next_implement',source:'r',outcome:'stage_passed',target:'back',loop:true,max_loops:2},
    {id:'clarify',source:'r',outcome:'design_conflict',target:'front',loop:true},
    {id:'pass',source:'r',outcome:'approved',target:'end'},
    {id:'ask',source:'r',outcome:'needs_human',target:null,source_handle:'top'},
  );
  const entry = {id:4,node_id:'r',route_state:'limited',outcome:'stage_passed',edge_id:'next_implement'};
  const run = {id:1,current_entry_id:4,status:'waiting_human',entries:[entry],graph:sanitizeGraphForApi(graph),
    nodes:{r:resolveDisplayNode(raw,modules),front:{name:'讨论'},back:{name:'实现'}}};
  const choices = workflowRouteChoices(run,entry);
  assert.deepEqual(choices.filter(c=>c.outcome==='stage_passed').map(c=>[c.edge_id,c.label,c.target_name]),
    [['next_stage','阶段通过','讨论'],['next_implement','阶段通过','实现']]);
  assert.equal(choices.find(c=>c.edge_id==='ask').target, null);
  const html = workflowOverviewHtml(run);
  assert.match(html,/等待人工 · 暂停/);
  assert.match(html,/class="wf-edge is-loop" data-wf-edge="clarify"/);
  assert.doesNotMatch(html,/is-loop" data-wf-edge="next_/);
  assert.match(workflowPlaybackHtml(run),/继续下一阶段/);
});

test('切换模块时同一个自动编号的不同自定义出口保留各自名称、条件和去向', () => {
  const { graph, raw, modules } = setup();
  const out = addWorkflowOutput(raw, modules, '样式返工', '布局错误');
  const edge = connectWorkflowEdge(graph, {sourceId:'r', outcome:out, targetId:'front'}, modules);
  modules.set('more', {
    id:'more', mode:'review_panel', agents:['new','other'], route_policy:'designated', route_agent:'new',
    outputs:['approved','changes_requested','branch'], output_labels:{branch:'法务审查'},
    output_conditions:{branch:'用户条款有变'},
  });
  applyWorkflowModule(graph, raw, 'more', modules, [{id:'new'},{id:'other'}]);
  const next = resolveDisplayNode(raw, modules);
  assert.deepEqual(next.agents,['new','other']);
  assert.equal(next.route_agent,'new');
  assert.equal(next.output_labels.branch,'法务审查');
  assert.equal(next.output_conditions.branch,'用户条款有变');
  assert.notEqual(edge.outcome,'branch');
  assert.equal(next.output_labels[edge.outcome],'样式返工');
  assert.equal(next.output_conditions[edge.outcome],'布局错误');
  assert.equal(graph.edges.length,2);
});

test('人工选线依据可选 edge_id，快照仅高亮选中的路径，不猜测同出口首条', () => {
  const { graph, raw, modules } = setup();
  graph.edges.push({ id:'front-fix', source:'r', outcome:'changes_requested', target:'front', condition:'页面布局' });
  const run = { graph, nodes:{r:resolveDisplayNode(raw, modules)}, entries:[{node_id:'r',outcome:'changes_requested'}] };
  const choices = workflowRouteChoices(run,run.entries[0]);
  assert.deepEqual(choices.filter(o=>o.outcome==='changes_requested').map(o=>o.edge_id), ['back-fix','front-fix']);
  run.available_routes = [{edge_id:'front-fix',outcome:'changes_requested',label:'返工',target:'front',target_name:'前端修正'}];
  assert.deepEqual(workflowRouteChoices(run,run.entries[0]).map(o=>o.edge_id), ['front-fix']);
  assert.doesNotMatch(workflowOverviewHtml(run), /data-wf-taken/);
  run.entries[0].edge_id='front-fix';
  assert.match(workflowOverviewHtml(run), /data-wf-taken="front-fix"/);
  assert.doesNotMatch(workflowOverviewHtml(run), /data-wf-taken="back-fix"/);
  run.entries.push({node_id:'r', route_state:'awaiting_choice'});
  assert.doesNotMatch(workflowOverviewHtml(run), /data-wf-taken/);
  run.entries[1].edge_id='back-fix';
  run.entries[1].route_state='limited';
  assert.doesNotMatch(workflowOverviewHtml(run), /data-wf-taken/);
  run.entries[1].route_state='traversed';
  assert.doesNotMatch(workflowOverviewHtml(run), /data-wf-taken="front-fix"/);
  assert.match(workflowOverviewHtml(run), /data-wf-taken="back-fix"/);
});

test('等待选线展示席位对应连线的建议，屏蔽重复执行，达到返工上限可继续', () => {
  const choices = [
    {outcome:'changes_requested', edge_id:'a', label:'打回修改', target_name:'后端'},
    {outcome:'changes_requested', edge_id:'b', label:'打回修改', target_name:'前端'},
  ];
  const entry = {id:9,node_id:'review',route_state:'awaiting_choice',votes:[
    {agent:'one',outcome:'changes_requested',edge_id:'b',reason:'布局<script>'},
    {agent:'two',outcome:'changes_requested',reason:'无明确选线'},
  ]};
  const run = {id:9,current_entry_id:9,status:'waiting_human',entries:[entry],nodes:{review:{mode:'review_panel'}}};
  const suggestions = workflowRouteRecommendations(entry, choices);
  assert.match(suggestions, /@one.*前端/);
  assert.match(suggestions, /布局&lt;script&gt;/);
  assert.doesNotMatch(suggestions, /后端|<script>/);
  assert.doesNotMatch(workflowPlaybackHtml(run), /data-wf-play="resume"/);
  entry.route_state='limited';
  assert.match(workflowPlaybackHtml(run), /data-wf-play="resume"/);
  run.nodes.review.mode = 'human';
  assert.match(workflowPlaybackHtml(run), /data-wf-play="resume"/);
  run.nodes.review.mode = 'worktree';
  entry.merge_commit = 'merged';
  assert.match(workflowPlaybackHtml(run), /data-wf-play="resume"/);
  entry.route_state = 'paused';
  assert.doesNotMatch(workflowPlaybackHtml(run), /data-wf-play="resume"/);
});

test('复用模块保留已保存的指定席位，不把别的群的席位替换为首席', () => {
  const participants = [{id:'gpt'}, {id:'gemini'}, {id:'kimi'}];
  const mod = {mode:'review_panel',agents:['kimi','gpt'],route_policy:'designated',route_agent:'kimi'};
  assert.deepEqual(moduleSeats(mod,participants), ['kimi','gpt']);
  assert.deepEqual(moduleSeats(mod,participants.slice(0,2)), ['gpt']);
  assert.deepEqual(moduleSeats({mode:'worktree'}, participants), ['gpt','gemini']);
  assert.deepEqual(moduleSeats({mode:'single'}, participants), ['gpt']);
  toggleModuleSeat(mod, 'gemini');
  assert.equal(mod.route_agent, 'kimi');
  toggleModuleSeat(mod, 'kimi');
  assert.deepEqual(mod.agents,['gpt','gemini']);
  assert.equal(mod.route_policy,'auto');
  assert.equal(mod.route_agent,undefined);
  const single = {mode:'single',agents:['a']};
  toggleModuleSeat(single,'b');
  assert.deepEqual(single.agents,['a','b']);
  assert.deepEqual(moduleSeats(single,[{id:'b'},{id:'a'}]),['a','b']);
});
