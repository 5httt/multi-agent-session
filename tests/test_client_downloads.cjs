const { test } = require('node:test');
const assert = require('node:assert/strict');
const { api } = require('../web/js/api.js');
const { mountClientDownloads } = require('../web/js/client_downloads.js');

test('DeepSeek Harness can refresh models without showing a login action', () => {
  const {localLoginControls,localRefreshButton} = require('../web/js/hub.js');
  const catalog = {source:'dsh',login_agent_id:'harness',can_refresh_models:true};
  assert.equal(localLoginControls(catalog),'');
  assert.match(localRefreshButton('harness'),/刷新模型/);
});

const codex = { id:'codex', name:'Codex', installed:true, version:'1.2.3', status:'unchecked',
  official_url:'https://example.test/codex', install_command:'npm install -g example' };
const buddy = { id:'workbuddy', name:'WorkBuddy', installed:false, status:'not_installed',
  official_url:'https://example.test/workbuddy', download_url:'https://example.test/setup.exe', download_label:'下载安装包' };

function panel(t, local = async () => ({ clients:[codex, buddy] })) {
  const root = { isConnected:true, innerHTML:'' };
  const body = { querySelector:() => root };
  t.mock.method(api, 'listClientReleases', local);
  return {
    root, load:() => mountClientDownloads(body, () => {}),
    click:dataset => root.onclick({target:{closest:() => ({dataset})}}),
    select:(id, checked) => root.onchange({target:{dataset:{releaseSelect:id}, checked}}),
  };
}

test('only fetches local metadata on entry, links to real downloads or official pages and shows commands', async t => {
  const p = panel(t);
  const check = t.mock.method(api, 'checkClientReleases', async () => {});
  await p.load();
  assert.equal(check.mock.callCount(), 0);
  assert.match(p.root.innerHTML, /1\.2\.3/);
  assert.match(p.root.innerHTML, /href="https:\/\/example.test\/setup.exe"/);
  assert.match(p.root.innerHTML, /下载安装包/);
  assert.match(p.root.innerHTML, /官网下载/);
  p.click({releaseDetails:'codex'});
  assert.match(p.root.innerHTML,/npm install -g example/);
  assert.match(p.root.innerHTML,/data-release-copy="codex"/);
});

test('one, selected and all-client checks merge results by ID and leave other rows intact', async t => {
  const p = panel(t);
  const check = t.mock.method(api,'checkClientReleases',async ids => ({clients:ids.map(id =>
    id === 'codex' ? {...codex,latest:'2.0.0',status:'update'} : {...buddy,status:'manual'})}));
  await p.load();
  await p.click({releaseCheck:'codex'});
  assert.match(p.root.innerHTML,/2\.0\.0/);
  assert.match(p.root.innerHTML,/有更新/);
  p.select('workbuddy',true);
  await p.click({releaseBatch:''});
  assert.match(p.root.innerHTML,/2\.0\.0/);
  p.select('workbuddy',false);
  await p.click({releaseBatch:''});
  assert.deepEqual(check.mock.calls.map(c => c.arguments[0]), [['codex'],['workbuddy'],['codex','workbuddy']]);
});

test('shows the Node requirement next to the Harness update without expanding the row', async t => {
  const dsh = {id:'dsh', name:'DeepSeek Harness', installed:true, official_url:'https://example.test/dsh'};
  const p = panel(t, async () => ({clients:[dsh]}));
  t.mock.method(api,'checkClientReleases',async () => ({clients:[{...dsh,node_requirement:'^24.22.3 || >=26.13.1'}]}));
  await p.load();
  await p.click({releaseCheck:'dsh'});
  assert.match(p.root.innerHTML, /Node\.js <code>\^24\.22\.3/);
});

test('late checks cannot overwrite a fresh local scan or a different tab',async t => {
  const p = panel(t);
  const { promise, resolve } = Promise.withResolvers();
  const check = t.mock.method(api, 'checkClientReleases', () => promise);
  await p.load();
  const old = p.click({releaseCheck:'codex'});
  p.click({releaseCheck:'codex'});
  assert.equal(check.mock.callCount(),1);
  await p.click({releaseRefresh:''});
  const stale = {clients:[{...codex,version:'stale'}]};
  resolve(stale);
  await old;
  assert.doesNotMatch(p.root.innerHTML,/stale/);
  const other = p.click({releaseCheck:'codex'});
  p.root.isConnected = false;
  p.root.innerHTML = 'other page';
  await other;
  assert.equal(p.root.innerHTML,'other page');
});

test('refreshable load errors, no unsafe URLs or unescaped metadata', async t => {
  let first = true;
  const p = panel(t, async () => {
    if(first) { first = false; throw new Error('Offline <b>'); }
    return {clients:[{...codex, name:'<img>', official_url:'javascript:bad', download_url:'file:///C:/bad'}]};
  });
  await p.load();
  assert.match(p.root.innerHTML,/Offline &lt;b&gt;/);
  await p.click({releaseRefresh:''});
  assert.doesNotMatch(p.root.innerHTML,/javascript:|file:\/\/|<img>/);
  assert.match(p.root.innerHTML,/&lt;img&gt;/);
});
