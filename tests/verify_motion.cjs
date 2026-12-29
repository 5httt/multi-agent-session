// Last check on an isolated page. Replay snapshots in memory, with no workflow actions or model calls.
const assert = require('node:assert/strict');

module.exports = async function verifyMotion(page) {
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.reload();
  await page.click('#tab-mode-chat');
  await page.waitForSelector('#sse-indicator.live', {state:'attached'});
  await page.waitForSelector('[data-comp-target="gpt"]');
  const toggle = page.locator('#btn-motion');
  assert.equal(await toggle.getAttribute('aria-pressed'), 'true');
  const receipt = (event_type,visibility='directed') => page.evaluate(async ({event_type,visibility}) => {
    const motion = await import('/js/activity_motion.js');
    motion.clearMotion();
    motion.activityEvent({event_type,visibility,actor:'gemini',target_agents:['gpt']});
    const svg = document.querySelector('body > svg.activity-trail');
    return svg && [svg.getAttribute('fill'),getComputedStyle(svg).pointerEvents];
  }, {event_type,visibility});
  assert.equal(await receipt('liaison_uncertain'),null);
  assert.equal(await receipt('liaison_accepted','private'),null);
  assert.deepEqual(await receipt('liaison_accepted'),['var(--gemini)','none']);
  assert.deepEqual(await receipt('agent_request'),['var(--violet)','none']);
  await toggle.click();
  assert.equal(await receipt('liaison_accepted'),null);
  await page.reload();
  await page.waitForSelector('#sse-indicator.live', {state:'attached'});
  assert.equal(await toggle.getAttribute('aria-pressed'), 'false');
  await toggle.click();
  await page.click('#tab-mode-code');
  const animate = await page.evaluate(async () => {
    const {state} = await import('/js/state.js');
    const {api} = await import('/js/api.js');
    const {refreshWorkflowRun,loadWorkflowForChat} = await import('/js/workflow_canvas.js');
    const cid = state.activeChatId;
    const graph = {nodes:[
      {id:'write',kind:'step',name:'代码实现',position:{x:70,y:70},mode:'worktree',agents:['gpt','gemini']},
      {id:'review',kind:'step',name:'代码审查',position:{x:455,y:70},mode:'review_panel',agents:['gpt']},
      {id:'end',kind:'end',name:'完成',position:{x:820,y:92}},
    ],edges:[
      {id:'submit',source:'write',target:'review',outcome:'completed'},
      {id:'fix',source:'review',target:'write',outcome:'changes_requested',loop:true,source_handle:'bottom',target_handle:'bottom'},
      {id:'ok',source:'review',target:'end',outcome:'approved'},
    ]};
    const review = {id:22,node_id:'review',status:'running',members:['gpt']};
    const write = {id:23,node_id:'write',mode:'worktree',status:'running',members:['gpt','gemini'],
      tasks:['gpt','gemini'].map((participant_id,i)=>({id:i+1,participant_id,status:'running'}))};
    let run = {id:856,status:'running',revision:5,current_entry_id:22,entries:[review],graph};
    api.listWorkflowRuns = async () => ({runs:[run]});
    api.getWorkflowRun = async () => run;
    await loadWorkflowForChat(cid);
    const root = document.querySelector('#code-workspace');
    const initial = root.querySelectorAll('.activity-trail').length;
    const sent = {...review,edge_id:'fix',route_state:'traversed',status:'completed'};
    run = {...run,current_entry_id:23,entries:[sent,write]};
    await refreshWorkflowRun(cid,run.id);
    const trails = () => [...root.querySelectorAll('.activity-trail')].map(el =>
      el.closest('[data-wf-edge]')?.dataset.wfEdge || el.closest('[data-wf-node]')?.dataset.wfNode);
    const moving = trails();
    const active = root.querySelector('[data-activity="running"]');
    const orbit = active && getComputedStyle(active,'::after').animationName;
    window.replay = async (step) => {
      if (step === 'merge') {
        const merged = {...write,merge_commit:'abc',edge_id:'submit',route_state:'traversed',status:'completed',
          tasks:write.tasks.map(t=>({...t,status:'succeeded'}))};
        run = {...run,current_entry_id:24,entries:[sent,merged,{...review,id:24}]};
      }
      if (step === 'pause') run = {...run,status:'waiting_human',wait_reason:{code:'user_pause',severity:'info',label:'已暂停'}};
      if (step === 'confirm') run = {...run,status:'waiting_human',wait_reason:{code:'human_confirmation',severity:'info',label:'等待确认'}};
      if (step === 'error') run = {...run,status:'waiting_human',wait_reason:{code:'failed',severity:'error',label:'执行出错'}};
      await refreshWorkflowRun(cid,run.id);
      return trails();
    };
    return {initial,moving,orbit};
  });
  assert.deepEqual(animate,{initial:0,moving:['fix','write','write'],orbit:'activity-orbit'});
  const particle = '#code-workspace [data-wf-edge="fix"] .activity-trail circle';
  await page.waitForFunction(s => {
    const group = document.querySelector(s)?.parentElement;
    return group && Number(getComputedStyle(group).opacity) > 0;
  }, particle);
  const x = () => page.locator(particle).first().evaluate(el => el.getBoundingClientRect().x);
  const first = await x();
  await page.waitForFunction(({first,particle}) => document.querySelector(particle)?.getBoundingClientRect().x < first-25,
    {first,particle});
  await page.evaluate(()=>window.replay('refresh'));
  await page.waitForSelector(particle, {state:'detached'});
  // The two seat trails start at the end of the wire animation.
  await page.waitForSelector('#code-workspace .activity-trail', {state:'detached'});
  assert.deepEqual(await page.evaluate(()=>window.replay('refresh')),[]);
  assert.deepEqual(await page.evaluate(()=>window.replay('merge')),['submit','write','write']);
  await page.emulateMedia({reducedMotion:'reduce'});
  await page.waitForSelector('#btn-motion:disabled');
  assert.equal(await page.locator('.activity-trail').count(),0);
  await page.emulateMedia({reducedMotion:'no-preference'});
  await page.waitForSelector('#btn-motion:enabled');
  assert.deepEqual(await page.evaluate(()=>window.replay('pause')),[]);
  await page.waitForSelector('#code-workspace [data-activity="paused"]');
  const animation = async (step) => page.evaluate(async step => {
    await window.replay(step);
    return document.querySelector('#code-workspace [data-activity]').getAnimations().map(a=>a.animationName || 'flash');
  },step);
  assert.deepEqual(await animation('pause'),[]);
  assert.deepEqual(await animation('confirm'),['activity-wait']);
  assert.deepEqual(await animation('error'),['flash']);
  await page.waitForFunction(()=>!document.querySelector('#code-workspace [data-activity]').getAnimations().length);
  assert.deepEqual(await animation('refresh'),[]);
  // Exercise a finished animation before the JS elapsed-time guard expires.
  await page.evaluate(async () => {
    await window.replay('pause');
    await window.replay('error');
    document.querySelector('#code-workspace [data-activity]').getAnimations()[0].finish();
  });
  assert.deepEqual(await animation('refresh'),[]);
};
