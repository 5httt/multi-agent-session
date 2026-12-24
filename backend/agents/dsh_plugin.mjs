// This plugin runs inside the selected dsh installation, with its own providers and history.
import { randomUUID } from 'node:crypto';
import { realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

export const name = 'workbench';
export const inject = ['agents', 'sessions', 'llm', 'agentDefaultModel'];

function send(type, fields) {
  process.stdout.write(JSON.stringify({workbench: 'dsh', type, ...fields}) + '\n');
}

async function receive() {
  const lines = createInterface({input: process.stdin, crlfDelay: Infinity});
  try {
    const {value} = await lines[Symbol.asyncIterator]().next();
    return JSON.parse(value);
  } finally {
    lines.close();
  }
}

function text(message) {
  return (message?.content ?? []).filter(block => block.type === 'text').map(block => block.text).join('');
}

async function run(ctx) {
  await ctx.get('loader')?.await();
  const request = await receive();
  if (request.catalog) {
    const models = [];
    for (const provider of ctx.llm.listProviders()) {
      for (const model of await ctx.llm.listModels(provider.id)) {
        let efforts = [];
        try {
          const info = await ctx.llm.resolveModelInfo(provider.id, model.id);
          efforts = info.reasoning?.efforts?.map(level => level.id) ?? [];
        } catch { /* Some providers publish model names only. */ }
        models.push({id: provider.id + '/' + model.id, name: model.name, provider: provider.name || provider.id, efforts});
      }
    }
    send('catalog', {models});
    return;
  }

  const resolver = createRequire(realpathSync(process.argv[1]));
  const load = id => import(pathToFileURL(resolver.resolve('@deepseek-ai/' + id)).href);
  const {installModelSelection} = await load('dsh-agent');
  const {createUserMessage} = await load('dsh-llm');
  const selection = {...ctx.agentDefaultModel.currentSelection()};
  if (request.model) {
    const slash = request.model.indexOf('/');
    if (slash >= 0) selection.provider = request.model.slice(0, slash);
    selection.model = request.model.slice(slash + 1);
    delete selection.reasoningEffort;
  }
  if (request.effort && request.effort !== 'auto') selection.reasoningEffort = request.effort;
  const options = {
    agentOptions: {...selection},
    setup(scope, agent) {
      installModelSelection(scope, {current: selection, assembled: undefined});
      if (request.session_id && agent?.model?.select) agent.model.select(selection);
    },
  };
  const handle = request.session_id
    ? await ctx.agents.resume({...options, resumeSessionId: request.session_id})
    : await ctx.agents.create({...options, sessionId: 'session-' + randomUUID(), meta: {cwd: process.cwd()}});
  const {agent} = handle;
  await agent.whenIdle();
  const session = agent.session;
  const start = session.seq;
  send('session', {id: session.id, model: selection.provider + '/' + selection.model});
  // Forward only public text and tool outcomes from this turn, never replayed history.
  const calls = new Map();
  let reason, reply;
  ctx.on('session/event', (owner, event) => {
    if (owner !== session || event.seq < start || (event.surfaceOp && event.surfaceOp !== 'append')) return;
    const data = event.data;
    if (event.type === 'turn/start') {
      reason = undefined;
    } else if (event.type === 'assistant/message') {
      const value = text(data.message);
      if (value) {
        reply = value;
        send('text', {text: value});
      }
    } else if (event.type === 'tool/call') {
      let inputs = data.arguments;
      if (typeof inputs === 'string') {
        try { inputs = JSON.parse(inputs); } catch { inputs = {}; }
      }
      calls.set(data.callId, data.name);
      send('tool', {call_id: data.callId, name: data.name, status: 'in_progress', inputs});
    } else if (event.type === 'tool/result') {
      const first = data.message.content?.[0];
      const result = first?.type === 'tool-result' ? first : data.message;
      const id = result.toolCallId ?? data.message.source?.callId;
      send('tool', {call_id: id, name: calls.get(id), output: text(result),
        status: data.error || result.isError ? 'failed' : 'completed'});
      calls.delete(id);
    } else if (event.type === 'turn/end') {
      reason = data.reason;
    }
  });
  agent.followup(createUserMessage({content: [{type: 'text', text: request.prompt}], source: {kind: 'user'}}));
  const steering = request.steering === true && typeof agent.steer === 'function';
  const input = steering ? createInterface({input: process.stdin, crlfDelay: Infinity}) : null;
  input?.on('line', line => {
    const message = JSON.parse(line);
    if (message.type !== 'steer' || message.session_id !== session.id || !Number.isSafeInteger(message.id)) return;
    const receipt = {id: message.id, session_id: session.id};
    try {
      agent.steer(createUserMessage({content: [{type: 'text', text: message.text}], source: {kind: 'user'}}));
      send('steer', {...receipt, accepted: true});
    } catch {
      send('steer', {...receipt, accepted: false});
    }
  });
  send('sent', {steering});
  try {
    await agent.whenIdle();
  } finally {
    input?.close();
  }
  await ctx.sessions.flush(session);
  if (reason?.kind !== 'completed') throw Error(reason?.error?.message || reason?.kind || '未收到本轮结束事件');
  send('done', {text: reply});
}

export function apply(ctx) {
  const exit = ctx.get('appExit');
  run(ctx).then(() => exit(0), error => {
    send('error', {message: error?.message || String(error)});
    exit(1);
  });
}
