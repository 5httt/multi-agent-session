const {test} = require('node:test');
const assert = require('node:assert/strict');
const {api, openSseStream, uploadDraftFiles} = require('../web/js/api.js');
const {entriesByFolder, mergeChatEvents, sidebarCounts, sidebarResults, waitingApprovals} = require('../web/js/chat_sync.js');

test('a late snapshot replaces only its own interval and patches old question states', () => {
  const old = [{id: 1, kind: 'message'}, {id: 3}, {id: 5}, {id: 7}, {id: 8}];
  const updates = [{id: 1, kind: 'note'}];
  const next = mergeChatEvents(old, {after: 3, cursor: 7, updates, events: [{id: 7, kind:'delta', text:'abc'}]});
  assert.deepEqual(next.map(e => e.id), [1, 3, 7, 8]);
  assert.equal(next[0].kind, 'note');
  assert.equal(next[2].text, 'abc');
  assert.equal(old[0].kind, 'message');
  assert.deepEqual(mergeChatEvents([], {after:0, cursor:0, events:[]}), []);
});

test('backend reset invalidates an old cursor and stale tail', () => {
  const old = [{id: 2}, {id: 100}];
  assert.deepEqual(mergeChatEvents(old, {after:0, cursor:1, events:[{id:1}]}, 100), [{id:1}]);
});

test('navigation searches all chats by project, folder or title and filters attention', () => {
  const projects = [{id:'p', name:'Project', path:'D:/Library', folder_id:'f'}];
  const chats = new Map([['p', [{id:'a', title:'demo', attention:'已暂停'}, {id:'b', title:'文档', busy:true, folder_id:'c'}]]]);
  const folders = [{id:'f',name:'研发'}, {id:'c',name:'资料'}];
  const results = (text, status) => sidebarResults(projects, chats, folders, text, status).map(x => x.chat?.id);
  assert.deepEqual(results('  DEMo ', 'all'), ['a']);
  assert.deepEqual(results('研发', 'busy'), ['b']);
  assert.deepEqual(results('资料 文档', 'all'), ['b']);
  assert.deepEqual(results('library','attention'), ['a']);
  assert.deepEqual(results('none','attention'), []);
});

test('folder grouping keeps source order, including unfiled entries, and counts each chat once', () => {
  const entries = [{id:'a', folder_id:'f', busy:true}, {id:'b', attention:'待处理'},
    {id:'c', folder_id:'f', busy:true, attention:'待授权'}, {id:'d', folder_id:null}];
  const groups = entriesByFolder(entries);
  assert.deepEqual(groups.get('f'), [entries[0], entries[2]]);
  assert.deepEqual(groups.get(null), [entries[1], entries[3]]);
  const chats = new Map([['1',entries], ['2',[]]]);
  assert.deepEqual(sidebarCounts(chats), {attention:2, busy:2, pending:new Map([['1',2],['2',0]])});
  const projects = [{id:'1', name:'one'}, {id:'2', name:'two'}];
  const results = (query, filter) => sidebarResults(projects, chats, [], query, filter).map(r => r.chat?.id);
  assert.deepEqual(results(' ', 'attention'), ['b','c']);
  assert.deepEqual(results('one 待授权', 'busy'), ['c']);
  assert.deepEqual(results('  TWO', 'all'), [undefined]);
});

test('only outstanding authorizations on live public runs appear in the action bar', () => {
  const q = {id: 2, event_type:'native_approval', native_approval:{options:['ok']}, run_id:4};
  const answer = {event_type:'native_approval_answer', refs:[2]};
  const runs = [{id:4,status:'running'}];
  assert.deepEqual(waitingApprovals([q],runs),[q]);
  assert.deepEqual(waitingApprovals([q,answer],runs),[]);
  assert.deepEqual(waitingApprovals([{...q,visibility:'private'}],runs),[]);
  assert.deepEqual(waitingApprovals([{...q,native_approval:null}],runs),[]);
  assert.deepEqual(waitingApprovals([q],[{id:4,status:'cancelled'}]),[]);
});

test('a successful HTTP status with a truncated message response cannot confirm sending', async t => {
  t.mock.method(global,'fetch',async () => new Response('{"seq":'));
  await assert.rejects(api.postMessage('room',{}), /响应/);
});

test('public and private drafts require valid receipts while controls keep their existing responses', async t => {
  let reply;
  t.mock.method(global, 'fetch', async () => Response.json(reply));
  const send = text => api.postMessage('room', {text});
  const whisper = () => api.sendParticipantCommand('room','gpt',{text:'hello',visibility:'private'});
  for (reply of [null, [], {}, {ok:false}, {error:'保存失败'}, {ok:true,seq:0}, {ok:true,seq:'12'}, {ok:true}]) {
    await assert.rejects(send('hello'), /响应|回执|保存失败/);
    await assert.rejects(whisper(), /响应|回执|保存失败/);
  }
  reply = {ok:true,seq:42};
  assert.deepEqual(await send('hello'), reply);
  assert.deepEqual(await whisper(), reply);
  reply = {ok:true};
  await assert.rejects(send('只讨论'), /回执/);
  await assert.rejects(send('新聊天 全部 测试'), /回执/);
  await assert.rejects(api.postMessage('room',{text:'暂停',mode:'note'}), /回执/);
  await assert.rejects(api.postMessage('room',{text:'暂停',targets:['gpt']}), /回执/);
  await assert.rejects(api.sendParticipantCommand('room','gpt',{text:'暂停'}), /回执/);
  for (reply of [{pause_state:{}}, {accepted:true,action:'pause'}]) {
    await assert.rejects(send('暂停'), /回执/);
  }
  reply = [{sessions:[]}];
  await assert.rejects(send('聊天列表'), /回执/);
  for (const [text, response] of [
    ['只讨论',{ok:true,seq:40}], ['恢复自动开发',{ok:true,seq:41}], ['新聊天 全部 测试',{ok:true,seq:42}],
    ['暂停',{pause_state:'stopping'}], ['停止',{accepted:true,action:'pause',id:41}],
    ['聊天列表',{gpt:{sessions:[]},error:{sessions:[]}}],
  ]) {
    reply = response;
    assert.deepEqual(await send(text), response);
  }
});

test('closing a chat during a batch ignores all remaining frames', async t => {
  const messages = [];
  t.mock.method(global,'fetch',async () => new Response('data: {"seq":1}\n\ndata: {"seq":2}\n\n',
    {headers:{'Content-Type':'text/event-stream'}}));
  await new Promise(resolve => {
    const stream = openSseStream('/events', {
      onEvent: (_, payload) => { messages.push(payload.seq); stream.close(); },
      onState: status => { if (status === 'closed') resolve(); },
    });
  });
  assert.deepEqual(messages,[1]);
});

test('uploads cannot attach a file without a complete receipt and file id', async t => {
  const responses = ['{"id":', '{}', '{"id":"attached"}'];
  t.mock.method(global, 'fetch', async () => new Response(responses.shift()));
  const upload = () => api.uploadChatAttachment('room',new Blob(['contents']));
  await assert.rejects(upload, /响应/);
  await assert.rejects(upload, /编号/);
  assert.equal((await upload()).id, 'attached');
});

test('batch uploads merge with the latest draft and preserve successful files after an error', async t => {
  let files = [];
  const errors = [];
  t.mock.method(api, 'uploadChatAttachment', async (cid, file) => {
    assert.equal(cid, 'room');
    if (file.name === 'no') throw new Error('上传中断');
    if (file.name === 'a') files.push({id:'library'});
    return {id:file.name, size_bytes:100};
  });
  const send = names => uploadDraftFiles('room', names.map(name => ({name})),
    () => files, list => {files = list;}, message => errors.push(message));
  await send(['a','no','b','b']);
  assert.deepEqual(files.map(f=>f.id), ['library','a','b']);
  assert.equal(files[2].size,100);
  assert.match(errors[0], /no.*上传中断/);
  await send(Array.from({length:14},(_, i) => String(i)));
  assert.equal(files.length,16);
  assert.match(errors[1], /16/);
});

test('closed event streams back off and keep every query parameter and the last received cursor', async t => {
  const calls = [], statuses = [];
  let stream;
  t.mock.method(global,'fetch',async url => {
    calls.push(url);
    if (calls.length === 2) stream.close();
    return new Response('id: 9\ndata: {"seq":9}\n\n', {headers:{'Content-Type':'text/event-stream; charset=utf-8'}});
  });
  const done = new Promise(resolve => {
    stream = openSseStream('/events?after=4&channel=chat', {onState: s => {
      statuses.push(s);
      if (s === 'closed') resolve();
    }});
  });
  await done;
  assert.ok(statuses.includes('reconnecting'));
  const url = new URL(calls[1], 'http://localhost');
  assert.equal(url.pathname, '/events');
  assert.equal(url.searchParams.get('channel'),'chat');
  assert.equal(url.searchParams.get('after'),'9');
});

test('HTML and immediately closed heartbeats cannot reset the stream retry delay', async t => {
  const waits = [], states = [];
  let stream, calls = 0;
  t.mock.method(global, 'setTimeout', (fn, ms) => { waits.push(ms); queueMicrotask(fn); });
  t.mock.method(global, 'fetch', async () => {
    calls++;
    if (calls === 1) return new Response('<html>loading</html>', {headers:{'Content-Type':'text/html'}});
    if (calls === 4) stream.close();
    return new Response(': connected\n\n', {headers:{'Content-Type':'text/event-stream'}});
  });
  await new Promise(resolve => {
    stream = openSseStream('/events', {onState: s => {
      states.push(s);
      if (s === 'closed') resolve();
    }});
  });
  assert.deepEqual(states.slice(0,2), ['connecting','reconnecting']);
  assert.deepEqual(waits, [800,1280,2048]);
});

test('missing heartbeats abort stalled requests and reconnect at the last cursor', async t => {
  t.mock.timers.enable({apis:['setInterval','setTimeout']});
  const flush = () => new Promise(resolve => setImmediate(resolve));
  const calls = [];
  let feed;
  t.mock.method(global,'fetch', async (url, {signal}) => {
    calls.push({url,signal});
    if (calls.length === 1) {
      return new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    }
    const body = new ReadableStream({start(controller) {
      feed = message => controller.enqueue(new TextEncoder().encode(message));
      signal.addEventListener('abort', () => controller.error(signal.reason));
    }});
    return new Response(body, {headers:{'content-type':'text/event-stream'}});
  });
  const messages = [];
  const stream = openSseStream('/events?after=3', {onEvent: (_, payload) => messages.push(payload.seq)});
  const advance = async ms => { t.mock.timers.tick(ms); await flush(); };
  try {
    await advance(36000);
    assert.equal(calls[0].signal.aborted,true);
    await advance(800);
    assert.equal(calls.length,2);
    for (let i = 0; i < 5; i++) {
      feed(': heartbeat\n\n');
      await flush();
      await advance(12000);
      assert.equal(calls[1].signal.aborted,false);
    }
    feed('id: 12\nevent: message\ndata: {"seq":12}\n\nid: 13\ndata: {"seq":');
    await flush();
    await advance(36000);
    assert.equal(calls[1].signal.aborted,true);
    await advance(800);
    assert.equal(calls[2].url,'/events?after=12');
    assert.deepEqual(messages,[12]);
  } finally {
    stream.close();
  }
  await advance(60000);
  assert.equal(calls.length,3);
});
