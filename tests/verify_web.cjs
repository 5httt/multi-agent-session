// Run with python -B -m tests.verify_web against an isolated, seeded workbench.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const cfg = JSON.parse(fs.readFileSync(0, 'utf8'));

function hold() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise,resolve};
}

async function verifyFilePreviewResize(page) {
  const longLine = 'abcdef'.repeat(200);
  const text = Array(110).fill(longLine).join('\n');
  const file = {kind:'text', path:'sample.md', name:'sample.md', size:text.length, text, line:1, end_line:2, next_line:111};
  const urls = /\/api\/chats\/[^/]+\/files?\?/;
  const serve = route => {
    const url = new URL(route.request().url());
    return route.fulfill({json:url.pathname.endsWith('/files') ? {entries:[file]} :
      url.searchParams.has('start_line') ? {...file, start_line:111, next_line:null} : file});
  };
  await page.route(urls, serve);
  const panel = page.locator('#file-preview-pane');
  const width = async () => (await panel.boundingBox()).width;
  const handle = panel.getByRole('separator');
  const viewport = page.viewportSize();
  await page.click('#btn-toggle-files');
  await page.click('[data-fp-open="sample.md"]');
  await page.waitForSelector('.fp-code');
  const code = panel.locator('.fp-code-wrap');
  for (const fraction of [0, 0.5, 1]) {
    const position = await code.evaluate((el, fraction) => {
      el.scrollTop = fraction * (el.scrollHeight - el.clientHeight);
      el.scrollLeft = 0;
      return {
        bottom:el.getBoundingClientRect().bottom, viewport:innerHeight,
        tall:el.scrollHeight > el.clientHeight, bar:el.offsetHeight - el.clientHeight - 2,
      };
    }, fraction);
    assert.ok(position.tall && position.bottom <= position.viewport, 'the bottom scrollbar must stay in the viewport');
    if (position.bar >= 10) {
      const {x, y, height} = await code.boundingBox();
      const barY = y + height - 1 - position.bar / 2;
      await page.mouse.move(x + 10, barY);
      await page.mouse.down();
      await page.mouse.move(x + 90, barY, {steps:5});
      await page.mouse.up();
      await page.waitForFunction(() => document.querySelector('.fp-code-wrap').scrollLeft > 0);
    } else {
      await code.evaluate(el => { el.scrollLeft = 200; }); // Hidden native scrollbars in some headless builds.
    }
    assert.ok(await code.evaluate(el => Math.abs(el.querySelector('.fp-ln').getBoundingClientRect().left -
      el.getBoundingClientRect().left) < 3), 'line numbers should remain visible');
  }
  await code.evaluate(el => el.scrollTo(600, el.scrollHeight));
  const scroll = () => code.evaluate(el => [el.scrollLeft, el.scrollTop]);
  const before = await scroll();
  await page.click('#fp-load-more');
  await code.locator('.fp-line').nth(110).waitFor({state:'attached'});
  assert.deepEqual(await scroll(), before, 'loading another page must preserve both axes');
  await code.evaluate(el => { el.scrollTop = el.scrollHeight / 2; });
  const firstLine = () => code.evaluate(el => {
    const {left, top} = el.getBoundingClientRect();
    return document.elementFromPoint(left + 15, top + 2).closest('.fp-line')?.querySelector('.fp-ln').textContent;
  });
  const anchor = await firstLine();
  assert.ok(anchor);
  await page.click('#fp-wrap');
  assert.equal(await firstLine(), anchor);
  assert.ok(await code.evaluate(el => el.scrollWidth <= el.clientWidth));
  assert.equal(await code.locator('.fp-code').first().textContent(), longLine);
  assert.equal(await code.locator('.fp-line.hl').count(), 2);
  await page.click('#fp-wrap');
  assert.equal(await firstLine(), anchor);
  assert.ok(await code.evaluate(el => el.scrollWidth > el.clientWidth));
  const initial = await width();
  const {x, y, width:w} = await handle.boundingBox();
  await page.mouse.move(x + w/2, y + 100);
  await page.mouse.down();
  await page.mouse.move(x + w/2 - 170, y + 100, {steps:5});
  await page.mouse.up();
  const wider = await width();
  assert.ok(wider > initial + 120 && wider > 560, 'drag should enlarge the file preview');
  await page.click('#fp-back-tree');
  assert.equal(await width(), wider);
  await handle.press('ArrowRight');
  assert.ok(await width() < wider);
  await handle.press('ArrowLeft');
  assert.equal(await width(), wider);
  await page.click('#fp-close');
  await page.click('#btn-toggle-files');
  assert.equal(await width(), wider);
  await page.setViewportSize({width:390, height:844});
  assert.ok(await width() <= 390, 'saved preview width must fit the screen');
  assert.ok(await page.isVisible('#fp-close'));
  await page.setViewportSize(viewport);
  await handle.dblclick();
  assert.equal(await width(), initial);
  await page.click('#fp-close');
  await page.unroute(urls, serve);
}

async function verifyDownloads(page) {
  // Use the real local catalog, but never query a publisher or start a client here.
  const checks = [];
  const clients = new Map();
  const checkRoute = '**/api/client-releases/check';
  await page.route(checkRoute, route => {
    const request = route.request();
    const {ids} = request.postDataJSON();
    checks.push([request.method(), ids]);
    return route.fulfill({json:{clients:ids.map(id => ({
      ...clients.get(id), installed:true, version:'1.0.0', latest:'1.1.0', status:'update',
      download_url:'https://example.invalid/' + id + '.tgz', download_label:'下载 npm 包（TGZ）',
    }))}});
  });
  const inventory = page.waitForResponse('**/api/client-releases');
  await page.click('[data-hub-tab="downloads"]');
  const response = await inventory;
  assert.equal(response.request().method(), 'GET');
  assert.ok(response.ok());
  for (const item of (await response.json()).clients) clients.set(item.id, item);
  await page.waitForSelector('[data-release="dsh"]');
  assert.equal(await page.locator('[data-release]').count(), clients.size);
  assert.deepEqual(checks, []);
  assert.equal(await page.getAttribute('[data-release-download="codex"]', 'href'), clients.get('codex').official_url);
  await page.click('[data-release-details="codex"]');
  await page.waitForSelector('[data-release-copy="codex"]');
  assert.ok((await page.innerText('[data-release="codex"]')).includes(clients.get('codex').install_command));
  await page.click('[data-release-check="codex"]');
  await page.waitForSelector('[data-release-download="codex"][download]');
  assert.equal(await page.getAttribute('[data-release-download="codex"]', 'href'), 'https://example.invalid/codex.tgz');
  assert.match(await page.innerText('[data-release="codex"]'), /有更新/);
  await page.check('[data-release-select="pi"]');
  await page.check('[data-release-select="dsh"]');
  await page.click('[data-release-batch]');
  await page.waitForSelector('[data-release-download="dsh"][download]');
  assert.deepEqual(checks, [['POST', ['codex']], ['POST', ['pi', 'dsh']]]);
  assert.equal(await page.locator('[data-release-download][download]').count(), 3);
  assert.ok(await page.isVisible('[data-release-copy="codex"]'));
  await page.route('**/api/agents/discover', route => route.fulfill({json:{profiles:[
    {kind:'provider', name:'Codex source', candidate_id:'source'},
    {kind:'cli', name:'Local CLI', candidate_id:'local'},
  ]}}), {times:1});
  const scan = page.waitForResponse('**/api/agents/discover');
  await page.click('[data-release-scan]');
  assert.ok((await scan).ok());
  await page.waitForSelector('#btn-hub-discover-go:enabled');
  assert.ok(await page.isVisible('[data-hub-tab="discover"][aria-selected="true"]'));
  assert.equal(await page.locator('.candidate-row').filter({hasText:'Codex source'}).locator('button').count(), 0);
  assert.ok(await page.locator('.candidate-row').filter({hasText:'Local CLI'}).locator('[data-import-idx]').isVisible());
  await page.unroute(checkRoute);
}

(async () => {
  const browser = await chromium.launch({ channel: cfg.channel, headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1366, height: 850 } });
    const errors = [];
    const requests = [];
    page.on('pageerror', e => { errors.push(e.message); console.error(e.stack); });
    page.on('request', req => {
      const url = new URL(req.url());
      if (url.pathname.startsWith('/api/')) requests.push(url.pathname);
    });
    page.setDefaultTimeout(10000);
    const shot = async name => {
      if (!cfg.screenshots) return;
      fs.mkdirSync(cfg.screenshots, { recursive: true });
      await page.screenshot({ path: path.join(cfg.screenshots, name + '.png'), animations:'disabled' });
    };
    let releaseSync;
    if (!cfg.presets && !cfg.liaison && !cfg.measure_only) {
      const gate = new Promise(resolve => { releaseSync = resolve; });
      await page.route('**/activate', async route => {
        await gate;
        await route.continue();
      }, { times: 1 });
    }
    await page.goto(cfg.url);
    if (cfg.liaison) {
      await require('./verify_liaison.cjs')(page, cfg, shot);
      assert.deepEqual(errors, []);
      console.log('PASS: contact, progress, queue, drafts, broadcast, mobile');
      return;
    }
    if (cfg.presets) {
      await require('./verify_presets.cjs')(page, cfg.room, shot);
      await require('./verify_motion.cjs')(page);
      assert.deepEqual(errors, []);
      console.log('PASS: preset library, graphs, human decision, completion and activity motion');
      return;
    }
    try {
      await page.locator('#timeline').getByText('第 30 组已通过。', {exact:false}).first().waitFor({timeout:4500});
      assert.equal(await page.locator('#timeline .msg-agent').count() < 30, true, 'first paint loaded all history');
      if (releaseSync) {
        assert.ok(requests.some(path => path.endsWith('/activate')));
        await page.fill('#draft', '同步期间仍可输入');
      }
    } finally { releaseSync?.(); }
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    console.log(JSON.stringify(await page.evaluate(() => ({
      readyMs: Math.round(performance.now()), elements: document.querySelectorAll('#timeline *').length,
      width: document.documentElement.scrollWidth,
      transfer: performance.getEntriesByType('resource').reduce((n, r) => n + (r.name.includes('/api/') ? r.encodedBodySize : 0), 0),
    }))), 'API requests', requests.length);
    await shot('chat');
    const measure = await page.evaluate(async rid => {
      const chat = '/api/chats/' + rid;
      const sample = async url => {
        const t = performance.now();
        const request = await fetch(url);
        const buf = await request.arrayBuffer();
        const obj = JSON.parse(new TextDecoder().decode(buf));
        return { ms: Math.round(performance.now() - t), bytes: buf.byteLength, events: obj.events.length, cursor: obj.cursor };
      };
      // Measure the request the page actually used, alongside the compatible
      // full endpoints. Never infer the live SSE cursor from the last summary.
      const first = performance.getEntriesByType('resource')
        .find(r => new URL(r.name).pathname === chat + '/view');
      const initial = await sample(first.name);
      const legacy = await sample(chat);
      const current = await sample(chat + '/view');
      const tail = await sample(chat + '/view?after=' + current.cursor);
      return { legacy, current, initial, tail };
    }, cfg.room);
    console.log(JSON.stringify(measure));
    assert.equal(measure.initial.cursor, measure.current.cursor);
    assert.ok(measure.initial.bytes < measure.current.bytes / 2, 'first page still contains most of the archive');
    assert.equal(measure.tail.events, 0);
    await page.setViewportSize({width:390, height:844});
    await page.waitForTimeout(250); // wait for the drawer transition
    await shot('mobile');
    if (cfg.measure_only) return;
    assert.equal(await page.inputValue('#draft'), '同步期间仍可输入');
    await page.fill('#draft', '');
    const first = await page.locator('#timeline .msg-agent').first().getAttribute('id');
    const initial = await page.locator('#timeline .msg-agent').count();
    await page.locator('#scroll-view').evaluate(el => { el.scrollTop = 0; });
    await page.waitForFunction(n => document.querySelectorAll('#timeline .msg-agent').length > n, initial);
    assert.ok(await page.locator('#scroll-view').evaluate(el => el.scrollTop > 50), 'lost position on prepend');
    assert.equal(await page.locator('#' + first).count(), 1);
    await page.click('#jump-latest');
    const fits = () => page.evaluate(() => ['.topbar','.chat-primary-col','.composer-foot'].every(s => {
      const el = document.querySelector(s);
      return el.clientWidth >= el.scrollWidth - 1;
    }));
    assert.ok(await fits(), 'mobile controls overflow');
    await page.setViewportSize({width:1366, height:850});
    await verifyFilePreviewResize(page);
    const traceLoads = () => requests.filter(path => path.endsWith('/activity')).length;
    assert.equal(traceLoads(), 0, 'first paint should not fetch historical tool details');
    assert.equal(await page.locator('[data-worker-call]').count(), 0, 'closed traces should be lazy');
    await page.locator('[data-worker-run] summary').last().click();
    await page.locator('[data-worker-call]').last().waitFor();
    assert.equal(await page.locator('[data-worker-call]').count(), 10);
    await page.locator('[data-worker-call] summary').last().click();
    await shot('tools');
    await page.locator('[data-worker-run] > summary').last().click();
    await page.locator('[data-worker-run] > summary').last().click();
    await page.locator('[data-worker-call]').last().waitFor();
    assert.equal(traceLoads(), 1, 'reopening a completed run should reuse its tool details');
    await page.locator('[data-worker-run] > summary').last().click();
    // Start typing before the history response arrives. The first match must
    // become visible, not just selected offscreen.
    let releaseHistory;
    const pendingHistory = new Promise(resolve => { releaseHistory = resolve; });
    await page.route(url => url.pathname.endsWith('/view') && url.searchParams.has('before'), async route => {
      await pendingHistory;
      await route.continue();
    }, {times:1});
    try {
      await page.click('#btn-find-message');
      await page.fill('#message-query', '第 1 组已通过');
    } finally { releaseHistory(); }
    await page.waitForFunction(() => {
      const hit = document.querySelector('#timeline .find-current')?.getBoundingClientRect();
      const view = document.querySelector('#scroll-view').getBoundingClientRect();
      return hit && hit.top < view.bottom && hit.bottom > view.top;
    }, null, {timeout:3500});
    await page.press('#message-query', 'Escape');
    await page.locator('#scroll-view').evaluate(el => { el.scrollTop = 0; });
    await page.click('#jump-latest');
    await page.waitForFunction(() => {
      const el = document.querySelector('#scroll-view');
      return el.scrollHeight - el.scrollTop - el.clientHeight < 10;
    });
    await require('./verify_triggers.cjs')(page, cfg);
    await require('./verify_coordination.cjs')(page, cfg);
    await require('./verify_navigation.cjs')(page, cfg, shot);
    await require('./verify_decisions.cjs')(page, cfg, hold);
    const activateCount = () => requests.filter(path => path.endsWith('/activate')).length;
    const initialCount = activateCount();
    await page.locator('[data-toggle-proj]').last().click();
    assert.equal(activateCount(), initialCount);
    await page.click('[data-nav-filter="attention"]');
    assert.equal(await page.locator('[data-open-chat]').count(), 1);
    assert.match(await page.innerText('#project-tree'), /检查发布清单/);
    await page.click('[data-nav-filter="all"]');
    await page.click('[data-comp-target="gpt"]');
    await page.click('#btn-composer-vis');
    await page.fill('#draft','只发给本群 GPT');
    // A second window saves newer text while the first is idle. Passive UI
    // updates in the first window must not write its stale text back to disk.
    const draftKey = 'workbench.composer.' + cfg.room;
    await page.evaluate(key => {
      const draft = JSON.parse(localStorage.getItem(key));
      localStorage.setItem(key, JSON.stringify({...draft, text:'另一个窗口正在编辑'}));
    },draftKey);
    await page.click('#tab-mode-code');
    await page.click('#tab-mode-chat');
    assert.equal(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).text,draftKey),'另一个窗口正在编辑');
    assert.equal(await page.inputValue('#draft'), '只发给本群 GPT');
    await page.click('#btn-composer-options');
    await page.fill('#once-model', 'fixture');
    await page.setInputFiles('#composer-file-input', {
      name:'notes.txt', mimeType:'text/plain', buffer:Buffer.from('project notes'),
    });
    await page.waitForSelector('#composer-attachments .att-chip');
    await page.keyboard.press('Control+k');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'nav-search');
    await page.fill('#nav-search','接口');
    await page.press('#nav-search', 'Enter');
    await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '整理接口约定' &&
      document.querySelector('[data-comp-target="gpt"]'));
    assert.equal(await page.inputValue('#draft'), '');
    assert.equal(await page.inputValue('#once-model'), '');
    assert.equal(await page.locator('#composer-attachments .att-chip').count(),0);
    await page.click('[data-open-chat="' + cfg.room + '"]');
    await page.waitForSelector('#timeline .msg-agent');
    assert.equal(await page.inputValue('#draft'), '只发给本群 GPT');
    assert.equal(await page.inputValue('#once-model'), 'fixture');
    assert.equal(await page.innerText('#btn-composer-vis'), '私聊');
    assert.ok(await page.isVisible('[data-comp-target="gpt"].selected'));
    const publicStream = '**/api/chats/' + cfg.room + '/events?*';
    const streamRequests = () => requests.filter(path => path === '/api/chats/' + cfg.room + '/events').length;
    const streamBefore = streamRequests();
    await page.route(publicStream, route => route.fulfill({contentType:'text/event-stream',body:': close\n\n'}), {times:1});
    await page.reload();
    await page.waitForSelector('#sse-indicator.reconnecting', {state:'attached'});
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    await page.waitForSelector('#connection-bar[hidden]', {state:'attached'});
    assert.equal(streamRequests(), streamBefore + 2);
    await page.waitForSelector('#timeline .msg-agent');
    assert.equal(await page.innerText('#btn-composer-vis'), '私聊');
    assert.match(await page.innerText('#composer-attachments'), /notes\.txt/);
    await page.click('[data-draft-att-del]');
    await page.evaluate(async () => {
      const {openPrivateDrawer} = await import('/js/inspector.js');
      await openPrivateDrawer('gpt');
    });
    await page.fill('#private-input','GPT 的单独草稿');
    await page.evaluate(async () => {
      const {api} = await import('/js/api.js');
      const original = api.uploadChatAttachment;
      const waiting = new Promise(done => { window.releaseAttachment = done; });
      api.uploadChatAttachment = async (...args) => {
        api.uploadChatAttachment = original;
        const receipt = await original(...args);
        await waiting;
        return receipt;
      };
    });
    await page.setInputFiles('#private-file-input', {
      name:'private.txt', mimeType:'text/plain', buffer:Buffer.from('whisper only'),
    });
    assert.ok(await page.isDisabled('#btn-private-send'));
    await page.route('**/participants/gemini/private?*', route => route.abort(), {times:1});
    await page.evaluate(async () => (await import('/js/inspector.js')).openPrivateDrawer('gemini'));
    await page.evaluate(() => window.releaseAttachment());
    assert.equal(await page.inputValue('#private-input'), '');
    assert.ok(await page.isVisible('[data-private-retry]'));
    await page.click('[data-private-retry]');
    await page.waitForSelector('#private-timeline .ins-empty');
    assert.equal(await page.locator('[data-priv-att-del]').count(),0);
    await page.evaluate(async () => (await import('/js/inspector.js')).openPrivateDrawer('gpt'));
    assert.equal(await page.inputValue('#private-input'), 'GPT 的单独草稿');
    await page.locator('#private-attachments').getByText('private.txt').waitFor();
    await page.click('[data-priv-att-del]');
    const privateReads = () => requests.filter(path => path.endsWith('/participants/gpt/private')).length;
    const readsBefore = privateReads();
    await page.click('#btn-private-send');
    await page.waitForSelector('#private-timeline [data-native-choice="2"]');
    assert.ok(privateReads() - readsBefore < 6, 'private text chunks should not each load the history');
    assert.equal(await page.locator('#timeline [data-native-question]').count(), 0);
    await page.click('#private-timeline [data-native-choice="2"]');
    await page.locator('#private-timeline').getByText('测试请求已处理，选项 2').first().waitFor();
    await page.click('#btn-private-close');
    await page.route('**/api/chats/'+cfg.room+'/view*', async route => {
      const response = await route.fetch();
      const json = await response.json();
      json.participants = json.participants.filter(s => s.id !== 'gpt');
      await route.fulfill({response, json});
    }, {times:1});
    await page.reload();
    await page.waitForSelector('.target-warning');
    assert.ok(await page.isDisabled('#btn-send'));
    assert.equal(await page.inputValue('#draft'), '只发给本群 GPT');
    await page.reload();
    await page.waitForSelector('#timeline .msg-agent');
    assert.equal(await page.innerText('#btn-composer-vis'), '私聊');
    await page.click('#btn-composer-vis');
    await page.fill('#draft','验证公开点名');
    await page.click('#btn-send');
    await page.waitForSelector('#running-bar [data-focus-question]');
    await page.click('#running-bar [data-focus-question]');
    await page.waitForSelector('#timeline [data-native-choice="1"]');
    assert.equal(await page.innerText('#phase-badge'), '待授权');
    assert.doesNotMatch(await page.innerText('#timeline'), /已派发 direct/);
    assert.ok(!await page.isVisible('#live-streams .stream-caret'));
    await shot('approval');
    await page.click('#timeline [data-native-choice="1"]');
    await page.locator('#timeline').getByText('测试请求已处理，选项 1').first().waitFor();
    await page.waitForSelector('#running-bar [data-focus-question]', {state:'hidden'});
    await page.locator('#phase-badge').filter({hasText:'已完成'}).waitFor();
    assert.doesNotMatch(await page.innerText('#timeline'), /GPT 的单独草稿|测试请求已处理，选项 2/);
    assert.equal(await page.inputValue('#once-model'), '');
    await page.click('[data-new-chat="' + cfg.pid + '"]');
    await page.waitForFunction(() => document.querySelector('#crumb-chat').textContent === '新题目' &&
      document.querySelectorAll('[data-comp-target]').length === 2);
    await shot('empty');
    assert.equal(await page.inputValue('#draft'), '');
    await require('./verify_project_rules.cjs')(page, cfg, hold);
    await page.click('[data-open-tab="flow"]');
    await page.waitForSelector('#inspector-body #fl-basic');
    assert.equal(await page.isVisible('#fl-manual'), false);
    await page.click('#btn-close-inspector');
    await page.click('#btn-theme');
    await shot('dark');
    await page.getByRole('button',{name:'切为仅讨论',exact:true}).click();
    await page.getByRole('button',{name:'恢复自动开发',exact:true}).click();
    await page.getByRole('button',{name:'切为仅讨论',exact:true}).waitFor();
    assert.equal((await page.innerText('#timeline')).match(/只讨论/g)?.length, 1);
    assert.equal((await page.innerText('#timeline')).match(/恢复自动开发/g)?.length, 1);
    await page.fill('#draft','只记录一次的旁白');
    await page.click('#btn-composer-options');
    await page.selectOption('#composer-mode', 'note');
    const ids = [];
    await page.route('**/messages', async route => {
      ids.push(route.request().postDataJSON().client_request_id);
      const response = await route.fetch();
      if (ids.length === 1) return route.fulfill({status:200, body:'{'});
      if (ids.length === 2) return route.fulfill({status:200, json:{}});
      await route.fulfill({response});
    });
    await page.click('#btn-send');
    await page.waitForSelector('#notice-bar:not([hidden])');
    assert.equal(await page.inputValue('#draft'), '只记录一次的旁白');
    await page.click('#btn-send');
    await page.waitForFunction(() => document.querySelector('#notice-bar').textContent.includes('回执'));
    assert.equal(await page.inputValue('#draft'), '只记录一次的旁白');
    const sharedKey = 'workbench.composer.' + await page.getAttribute('[data-open-chat].active', 'data-open-chat');
    await page.evaluate(key => {
      const draft = JSON.parse(localStorage.getItem(key));
      localStorage.setItem(key, JSON.stringify({...draft, text:'另一窗口的新私聊', targets:['gpt'],
        visibility:'private', attachments:[{id:9999,name:'other-window.txt'}]}));
    },sharedKey);
    await page.click('#btn-send');
    await page.waitForFunction(() => !document.querySelector('#draft').value);
    assert.equal(await page.evaluate(key => JSON.parse(localStorage.getItem(key)).text,sharedKey),'另一窗口的新私聊');
    assert.equal(await page.locator('#composer-attachments .att-chip').count(),0);
    assert.ok(await page.isDisabled('#btn-send'));
    assert.equal(ids.length,3);
    assert.equal(new Set(ids).size,1);
    const note = page.locator('#timeline .msg-user').filter({hasText:'只记录一次的旁白'});
    await note.first().waitFor();
    assert.equal(await note.count(),1);
    await page.fill('#draft','临时断线草稿');
    await page.route('**/api/sidebar', route => route.abort(), {times:1});
    await page.reload();
    await page.waitForSelector('#connection-bar:not([hidden])');
    await page.click('#retry-connection');
    await page.waitForSelector('#connection-bar[hidden]', {state:'attached'});
    await page.waitForSelector('#timeline .msg-user');
    assert.equal(await page.inputValue('#draft'), '临时断线草稿');
    const cid = await page.getAttribute('[data-open-chat].active', 'data-open-chat');
    const release = hold();
    const committed = page.waitForRequest(req => req.url().endsWith('/messages'));
    await page.route('**/messages', async route => {
      const response = await route.fetch();
      await release.promise;
      await route.fulfill({response});
    }, {times:1});
    await page.click('#btn-send');
    const receipt = (await committed).response();
    await page.fill('#draft','下一条旁白');
    await page.click('[data-open-chat="' + cfg.room + '"]');
    await page.waitForSelector('#timeline .msg-agent');
    await page.fill('#draft','另一个群的文字');
    release.resolve();
    assert.ok((await receipt).ok());
    assert.equal(await page.inputValue('#draft'),'另一个群的文字');
    await page.click('[data-open-chat="' + cid + '"]');
    await page.locator('#timeline .msg-user').filter({hasText:'临时断线草稿'}).first().waitFor();
    assert.equal(await page.inputValue('#draft'), '下一条旁白');
    const flow = await page.evaluate(async id => {
      const {api} = await import('/js/api.js');
      const {revision} = await api.getWorkflowDraft(id);
      const graph = {
        nodes:[{id:'start',kind:'start'},{id:'gate',module:'approval'},{id:'end',kind:'end'}],
        edges:[{id:'a',source:'start',target:'gate',outcome:'next'},
          {id:'b',source:'gate',target:'end',outcome:'approved'},
          {id:'c',source:'gate',target:'end',outcome:'rejected'}],
      };
      await api.saveWorkflowDraft(id,{revision,graph});
      return api.startWorkflowRun(id,{request_id:'test-wait'});
    }, cid);
    assert.equal(flow.status,'waiting_human');
    await page.route('**/api/chats/' + cid + '/events?*', route => route.abort(), {times:1});
    await page.reload();
    await page.waitForSelector('#sse-indicator.reconnecting', {state:'attached'});
    await page.click('#retry-connection');
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    await page.waitForSelector('#connection-bar[hidden]', {state:'attached',timeout:3000});
    await page.locator('#phase-badge').filter({hasText:'待人工确认'}).waitFor();
    await page.waitForSelector('[data-open-workflow-view]');
    assert.equal(await page.innerText('#workflow-mode-badge'),'待人工确认');
    assert.equal(await page.locator('[data-ctrl]').count(),0);
    assert.equal(await page.inputValue('#draft'), '下一条旁白');
    await shot('waiting');
    await page.click('#btn-toggle-inspector');
    await page.click('.ins-tab[data-tab="flow"]');
    await page.locator('[data-flow-step="gate"]').filter({hasText:'由我选择'}).waitFor();
    assert.equal(await page.locator('[data-flow-reviewer]').count(), 0);
    assert.match(await page.innerText('.flow-summary'), /本次运行 #/);
    await page.click('#btn-close-inspector');
    // A manual gate contributes to elapsed wall time, including after a reload.
    await page.click('#tab-mode-workflow');
    const dockTimer = '.wf-run-dock-head .workflow-elapsed';
    const initialTime = await page.innerText(dockTimer);
    assert.match(initialTime, /\d{2,}:\d{2}:\d{2}/);
    await page.waitForFunction(([selector, initial]) => {
      const clock = document.querySelector(selector);
      return clock?.innerText && clock.innerText !== initial;
    }, [dockTimer, initialTime], {timeout:3500});
    await page.click('#tab-mode-chat');
    await page.click('[data-nav-filter="attention"]');
    assert.ok(await page.isVisible('[data-open-chat="' + cid + '"]'));
    const reminders = () => page.locator('#nav-attention').evaluate(el => Number(el.textContent));
    const beforeIgnore = await reminders();
    await page.locator('#contextual-controls [data-toggle-attention]').filter({hasText:'忽略提醒'}).click();
    await page.locator('[data-open-chat="' + cid + '"]').waitFor({state:'detached'});
    assert.equal(await reminders(), beforeIgnore - 1);
    assert.equal(await page.innerText('#workflow-mode-badge'), '待人工确认');
    assert.equal(await page.locator('#running-bar .wait-reason').count(), 0);
    assert.ok(await page.isVisible('[data-open-workflow-view]'));
    const runs = await page.evaluate(async id => (await import('/js/api.js')).api.listWorkflowRuns(id), cid);
    assert.deepEqual(runs.runs.map(r => [r.id, r.status]), [[flow.id,'waiting_human']]);
    const catalog = hold();
    await page.route('**/api/accounts', async route => {
      await catalog.promise;
      await route.continue();
    }, {times:1});
    await page.reload();
    try {
      await page.locator('#timeline .msg-user').first().waitFor({timeout:3000});
      assert.equal(await page.inputValue('#draft'), '下一条旁白');
      await page.fill('#draft','账号加载期间的草稿');
    } finally {
      catalog.resolve();
    }
    await page.waitForSelector('#sidebar-runner-dots > *');
    assert.equal(await page.inputValue('#draft'), '账号加载期间的草稿');
    await page.locator('#contextual-controls [data-toggle-attention]').filter({hasText:'恢复提醒'}).waitFor();
    await page.click('[data-nav-filter="all"]');
    const menu = page.locator('[data-manage="chats"][data-id="' + cid + '"]');
    await menu.hover();
    await menu.click();
    await page.locator('.library-actions [data-toggle-attention]').filter({hasText:'恢复提醒'}).click();
    await page.locator('[data-open-chat="' + cid + '"] .chat-status.attention').waitFor();
    assert.equal(await reminders(), beforeIgnore);
    await page.waitForSelector('#running-bar [data-wait-code="human_confirmation"]');
    await page.setViewportSize({width:360,height:780});
    assert.ok(await fits(), 'workflow waiting state must fit a narrow window');
    assert.ok(await page.locator('#crumb-chat').evaluate(el => el.clientWidth >= Math.min(65,el.scrollWidth)), 'chat title squeezed by status');
    await shot('mobile-waiting');
    await page.evaluate(async ({cid,flow}) => (await import('/js/api.js')).api.workflowRunAction(cid, flow.id, {
      request_id:'finish-via-gate', entry_id:flow.current_entry_id, action:'select', outcome:'approved', note:'人工验收'
    }), {cid,flow});
    await page.waitForSelector('#delivery-toast:not([hidden])');
    assert.match(await page.innerText('#delivery-toast'),/工作流.*已完成/);
    await page.click('#delivery-toast [data-report-view]');
    await page.locator('[data-report-body]').filter({hasText:'人工'}).waitFor();
    const finalTime = await page.innerText('[data-report-body] .workflow-elapsed');
    assert.match(finalTime, /\d{2,}:\d{2}:\d{2}/);
    await page.click('[data-close-reports]');
    await page.waitForSelector('#timeline [data-completion-id]');
    const cardTimer = '#timeline .completion-card .workflow-elapsed';
    assert.equal(await page.innerText(cardTimer), finalTime);
    assert.equal(await page.inputValue('#draft'), '账号加载期间的草稿');
    await page.setViewportSize({width:1366,height:850});
    await page.reload();
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    assert.equal(await page.innerText(cardTimer), finalTime, 'reloaded delivery must retain its final duration');
    await page.click('#nav-hub');
    await page.waitForSelector('#view-hub:not([hidden])');
    await verifyDownloads(page);
    await page.click('[data-new-chat="' + cfg.pid + '"]');
    await page.waitForSelector('#view-chat:not([hidden]) [data-open-tab="flow"]', {timeout:3000});
    assert.notEqual(await page.getAttribute('[data-open-chat].active', 'data-open-chat'),cid);
    assert.equal(await page.inputValue('#draft'), '');
    await require('./verify_inspector.cjs')(page, cfg);
    await require('./verify_coordination.cjs').verifyCompletion(page, cfg);
    await page.click('[data-custom-chat="' + cfg.pid + '"]');
    await page.click('#chat-form summary');
    await page.uncheck('[name="cm-agent"][value="gpt"]');
    await page.click('#cm-submit');
    await page.waitForFunction(() => document.querySelectorAll('[data-comp-target]').length === 1);
    const onlyGemini = await page.getAttribute('[data-open-chat].active', 'data-open-chat');
    await page.evaluate(async id => {
      const {api} = await import('/js/api.js');
      const {revision} = await api.getWorkflowDraft(id);
      const graph = {
        nodes:[{id:'start',kind:'start'}, {id:'review',module:'review',agents:['gemini']}, {id:'end',kind:'end'}],
        edges:[{id:'go',source:'start',target:'review',outcome:'next'},
               {id:'ok',source:'review',target:'end',outcome:'approved'},
               {id:'no',source:'review',target:'end',outcome:'changes_requested'}],
      };
      await api.saveWorkflowDraft(id,{revision,graph});
    },onlyGemini);
    await page.reload();
    await page.waitForSelector('#sse-indicator.live', {state:'attached'});
    await page.click('#tab-mode-workflow');
    await page.click('#btn-toggle-inspector');
    await page.click('.ins-tab[data-tab="project"]');
    await page.waitForSelector('[data-project-seat="gemini"]');
    assert.equal(await page.locator('[data-project-seat]').count(), 1);
    assert.equal(await page.locator('#ins-sync-all, [data-sync-one]').count(), 0);
    assert.match(await page.innerText('[data-project-seat="gemini"]'), /额度/);
    await shot('current-seats');
    await page.click('[data-configure-seat="gemini"]');
    await page.waitForSelector('[data-seat-model="gemini"]');
    await page.click('#btn-close-inspector');
    await page.dblclick('[data-wf-node="review"]');
    await page.locator('[data-wfi-join-agent="gpt"]').filter({hasText:'Codex'}).click();
    assert.equal(await page.inputValue('#sf-agent'),'gpt');
    await page.click('#sf-submit');
    await page.locator('[data-wfi-toggle-seat="gpt"]').filter({hasText:'Codex'}).waitFor();
    // The same Codex client may occupy multiple seats in one block.
    await page.click('#wfi-add-chat-seat');
    assert.match(await page.innerText('#sf-agent option[value="gpt"]'), /Codex/);
    await page.selectOption('#sf-agent', 'gpt');
    assert.equal(await page.inputValue('#sf-id'), 'gpt-2');
    await page.selectOption('#sf-model','fixture');
    await page.click('#sf-submit');
    await page.waitForSelector('[data-wfi-toggle-seat="gpt-2"][aria-pressed="true"]');
    await page.locator('[data-wfi-expand-seat="gpt-2"]').filter({hasText:'fixture'}).waitFor();
    await page.click('[data-wfi-join-agent="claude"]');
    assert.equal(await page.inputValue('#sf-agent'),'claude');
    await page.click('#sf-submit');
    await page.waitForSelector('[data-wfi-toggle-seat="claude"][aria-pressed="true"]');
    const saved = page.waitForResponse(r => r.url().endsWith('/workflow') && r.request().method() === 'PUT');
    await page.click('#wf-btn-save');
    assert.ok((await saved).ok());
    const savedAgents = await page.evaluate(async id =>
      (await (await import('/js/api.js')).api.getWorkflowDraft(id)).graph.nodes.find(n => n.id === 'review').agents,
      onlyGemini);
    assert.deepEqual(savedAgents,['gemini','gpt','gpt-2','claude']);
    await shot('workflow-seats');
    await page.click('#btn-toggle-inspector');
    await page.click('.ins-tab[data-tab="project"]');
    const cards = page.locator('[data-project-seat]');
    assert.equal(await cards.count(), 4);
    assert.match(await page.innerText('[data-project-seat="gpt-2"]'), /fixture/);
    const quotaUrl = '**/api/accounts/*/quota';
    await page.route(quotaUrl, route => route.fulfill({json:{windows:[{minutes:300,remaining_percent:42}]}}));
    await page.click('[data-project-seat="gpt"] [data-quota-refresh]');
    await page.locator('[data-project-seat="gpt-2"]').filter({hasText:'剩余 42%'}).waitFor();
    assert.doesNotMatch(await page.innerText('[data-project-seat="gemini"]'), /剩余 42%/);
    await page.unroute(quotaUrl);
    await shot('multi-seat-quotas');
    await page.click('#btn-close-inspector');
    await require('./verify_workflow_routes.cjs')(page, onlyGemini, shot);
    const pi = await page.evaluate(async () => {
      const {api} = await import('/js/api.js');
      const provider = await api.createProvider({name:'Fixture Provider', protocol:'openai_compatible', base_url:location.origin});
      const agent = await api.createAgent({name:'Pi', source_kind:'custom_cli', command:['mock-pi'], adapter:'pi'});
      const saved = await api.createAgent({name:'Saved Pi', source_kind:'custom_cli', command:['mock-pi'],
        adapter:'pi', provider_id:provider.id, model:'saved-model', effort:'high'});
      const legacy = await api.createAgent({name:'Saved gateway', source_kind:'api', provider_id:provider.id,
        model:'old-model', effort:'medium', params:{api:'responses',stream:false}});
      return {aid:agent.id, pid:provider.id, saved:saved.id, legacy:legacy.id};
    });
    await page.route('**/api/agents/' + pi.aid + '/models/refresh', route => route.fulfill({json:{
      agent_id:pi.aid, client_name:'Pi', source:'pi', login_agent_id:pi.aid, auth_methods:[],
      can_refresh_models:true, catalog_loaded:true, models:{'local/demo':{}}
    }}));
    await page.reload();
    await page.click('#nav-hub');
    await page.waitForSelector('[data-local-edit="' + pi.aid + '"]');
    const importControls = '#btn-hub-add-provider, [data-hub-tab="providers"], [data-import-api], ' +
      '[data-select-api], [data-edit-agent-prov], [data-gemini-key]';
    assert.equal(await page.locator(importControls).filter({visible:true}).count(), 0);
    await page.click('[data-local-edit="' + pi.aid + '"]');
    await page.waitForSelector('#ag-model-sel option[value="local/demo"]', {state:'attached'});
    assert.equal(await page.isVisible('#ag-provider'), false);
    await page.selectOption('#ag-model-sel', 'local/demo');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    await page.click('[data-hub-tab="agents"]');
    await page.waitForSelector('[data-edit-agent="' + pi.saved + '"]');
    assert.equal(await page.locator(importControls).filter({visible:true}).count(), 0);
    await page.click('#btn-hub-add-agent');
    assert.equal(await page.inputValue('#ag-kind'), 'cli');
    assert.equal(await page.locator('#ag-kind option[value="api"]:not([disabled]):not([hidden])').count(), 0);
    await page.selectOption('#ag-kind','custom_cli');
    await page.selectOption('#ag-adapter','pi');
    assert.equal(await page.isVisible('#ag-provider'), false);
    await page.click('.modal-foot [data-close-modal]');
    await page.click('[data-edit-agent="' + pi.saved + '"]');
    await page.selectOption('#ag-adapter','dsh');
    await page.selectOption('#ag-adapter','pi');
    await page.fill('#ag-prompt','保留已有绑定');
    assert.equal(await page.isVisible('#ag-provider'), false);
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    const bindings = await page.evaluate(async ({aid,saved}) => {
      const {api} = await import('/js/api.js');
      const local = await api.getAgent(aid);
      const old = await api.getAgent(saved);
      return [local.model, local.source_config.provider_id || null, old.source_config.provider_id, old.model, old.effort, old.role_prompt];
    }, pi);
    assert.deepEqual(bindings,['local/demo',null,pi.pid,'saved-model','high','保留已有绑定']);
    assert.ok(!requests.includes('/api/agents/' + pi.aid + '/login'));
    await shot('pi-local');
    await page.click('[data-edit-agent="' + pi.legacy + '"]');
    await page.selectOption('#ag-kind','cli');
    await page.selectOption('#ag-kind','api');
    if (!await page.isVisible('#ag-temp')) await page.click('#ag-form details:has(#ag-api-mode) summary');
    assert.ok(await page.isVisible('#ag-temp'));
    assert.equal(await page.locator('#ag-provider:visible, #ag-api-mode:visible, #ag-stream:visible').count(), 0);
    await page.fill('#ag-prompt','编辑已有角色');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    const legacy = await page.evaluate(async id => (await import('/js/api.js')).api.getAgent(id), pi.legacy);
    assert.deepEqual([legacy.source_config.provider_id, legacy.model, legacy.effort, legacy.source_config.params.api,
      legacy.source_config.params.stream, legacy.role_prompt], [pi.pid,'old-model','medium','responses',false,'编辑已有角色']);

    // Keep the dormant import flow covered without exposing a switch in the app.
    await page.route('**/js/hub.js', async route => {
      const response = await route.fetch();
      const body = (await response.text()).replace('const DIRECT_API_IMPORT = false;', 'const DIRECT_API_IMPORT = true;');
      await route.fulfill({response, body});
    }, {times:1});
    await page.reload();
    await page.click('#nav-hub');
    await page.click('[data-select-api="' + pi.aid + '"]');
    await page.waitForSelector('#ag-model-sel option[value="local/demo"]', {state:'attached'});
    assert.equal(await page.locator('[data-local-auth="' + pi.aid + '"]').count(),0);
    await page.selectOption('#ag-provider',pi.pid);
    await page.selectOption('#ag-model-sel','__custom__');
    await page.fill('#ag-model','fixture-model');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    await page.click('[data-hub-tab="agents"]');
    await page.click('[data-edit-agent="' + pi.aid + '"]');
    await page.waitForSelector('#ag-provider');
    assert.equal(await page.inputValue('#ag-provider'),pi.pid);
    assert.equal(await page.inputValue('#ag-model'),'fixture-model');
    assert.ok(!requests.includes('/api/agents/' + pi.aid + '/login'));
    await shot('pi-provider');
    await page.click('.modal-foot [data-close-modal]');
    await page.click('[data-import-api="' + pi.aid + '"]');
    await page.waitForSelector('#pf-name');
    assert.equal(await page.locator('#pf-proto option[value="webhook"]').count(), 0);
    assert.equal(await page.inputValue('#ag-model'), '');
    await page.fill('#pf-name','Pi direct');
    await page.fill('#pf-url',new URL(page.url()).origin);
    await page.fill('#ag-model','demo/flash');
    await page.fill('#ag-prompt','保留 Pi 角色');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-err:not([hidden])');
    assert.match(await page.innerText('#ag-err'), /API Key/);
    await page.click('[data-auth-mode="none"]');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    const binding = await page.evaluate(async (id) => {
      const {api} = await import('/js/api.js');
      const a = await api.getAgent(id);
      const p = (await api.listProviders()).providers.find(x => x.name === 'Pi direct');
      return [a.source_kind,a.source_config.adapter,a.source_config.provider_id === p.id,
        a.model,a.role_prompt,p.protocol,a.source_config.command];
    }, pi.aid);
    assert.deepEqual(binding,['custom_cli','pi',true,'demo/flash','保留 Pi 角色','openai_compatible',['mock-pi']]);
    await page.click('[data-import-api="' + pi.aid + '"]');
    await page.fill('#pf-name','Pi manual');
    await page.fill('#pf-url',new URL(page.url()).origin);
    await page.click('[data-auth-mode="env"]');
    await page.fill('#pf-env','env:PI_TEST_KEY');
    await page.route('**/api/providers/*/test', route => route.fulfill({json:{models:{}}}), {times:1});
    const tested = page.waitForResponse('**/api/providers/*/test');
    await page.click('#ag-test-prov-btn');
    await tested;
    await page.waitForSelector('#ag-pi-fields[hidden]', { state:'attached' });
    await page.fill('#ag-model','manual-id');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    const manual = await page.evaluate(async (id) => {
      const {api} = await import('/js/api.js');
      const a = await api.getAgent(id);
      const matches = (await api.listProviders()).providers.filter(p => p.name === 'Pi manual');
      return [matches.length,matches[0].secret_ref,a.source_config.provider_id === matches[0].id,a.model];
    }, pi.aid);
    assert.deepEqual(manual,[1,'env:PI_TEST_KEY',true,'manual-id']);
    assert.ok(!requests.includes('/api/agents/' + pi.aid + '/login'));
    await page.click('#btn-hub-add-agent');
    await page.fill('#ag-name','DeepSeek Harness');
    await page.selectOption('#ag-kind','custom_cli');
    await page.selectOption('#ag-adapter','dsh');
    await page.fill('#ag-cmd','mock-dsh');
    assert.equal(await page.inputValue('#ag-model-sel'),'');
    const created = page.waitForResponse(r => r.url().endsWith('/api/agents') && r.request().method() === 'POST');
    await page.click('#ag-submit');
    const harness = await created;
    assert.ok(harness.ok(), await harness.text());
    const {id: dsh} = await harness.json();
    await page.waitForSelector('#ag-form',{state:'detached'});
    await page.route('**/api/agents/' + dsh + '/models/refresh', route => route.fulfill({json:{
      agent_id:dsh, client_name:'DeepSeek Harness', source:'dsh', auth_methods:[],
      can_refresh_models:true, catalog_loaded:true, models:{'local/example':{}}
    }}));
    await page.click('[data-edit-agent="' + dsh + '"]');
    await page.click('#ag-acp-models');
    await page.waitForSelector('#ag-model-sel option[value="local/example"]', {state:'attached'});
    assert.equal(await page.locator('[data-local-auth="' + dsh + '"], #ag-login-btn').count(),0);
    await page.selectOption('#ag-model-sel','__custom__');
    assert.equal(await page.getAttribute('#ag-model','placeholder'),'provider/model');
    await page.selectOption('#ag-model-sel','local/example');
    await page.click('#ag-submit');
    await page.waitForSelector('#ag-form',{state:'detached'});
    const updated = await page.evaluate(async id => (await import('/js/api.js')).api.getAgent(id), dsh);
    assert.equal(updated.source_config.adapter, 'dsh');
    assert.equal(updated.model, 'local/example');
    assert.ok(!requests.includes('/api/agents/' + dsh + '/login'));
    assert.deepEqual(errors, []);
    console.log('PASS: layout, activity, search, draft isolation, defaults, retry, reconnect, workflow, routes, downloads, Pi local and saved bindings, gated API import, DSH');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
