import { escapeHtml } from './markdown.js';
import { api } from './api.js';
import { cleanStreamText, parseToolEvent } from './state.js';

// Completed runs are immutable. Both views share a request, scoped to the open chat.
const activity = new Map();
export function clearRunActivity() { activity.clear(); }
export function cachedRunActivity(id) { return activity.get(id)?.events; }
export function loadRunActivity(cid, id) {
  if (activity.has(id)) return activity.get(id).promise;
  const item = {};
  item.promise = api.runActivity(cid, id).then(({events}) => {
    item.events = events;
    return events;
  }).catch(error => {
    if (activity.get(id) === item) activity.delete(id);
    throw error;
  });
  activity.set(id, item);
  return item.promise;
}

export function isWorkerEvent(e) {
  return e.run_id && e.visibility !== 'private' && e.kind !== 'reasoning_delta' && e.event_type !== 'reasoning_delta' &&
    (e.kind === 'delta' || e.kind === 'tool' || ['progress', 'native_approval', 'native_approval_answer'].includes(e.event_type));
}

export function workerSteps(events, runId) {
  const steps = [], calls = new Map(), questions = new Map();
  let paragraph = null;
  for (const e of events) {
    if (e.run_id !== runId || !isWorkerEvent(e)) continue;
    const id = e.seq || e.id;
    if (e.kind === 'delta') {
      if (!paragraph) {
        paragraph = {kind:'text', id, text:''};
        steps.push(paragraph);
      }
      paragraph.text += e.text || '';
      continue;
    }
    paragraph = null;
    if (e.kind === 'tool') {
      const receipt = e.tool_receipt || parseToolEvent(e.text);
      const key = receipt.call_id;
      const finished = /^(completed|done|success|ok|failed|error|denied|declined|cancelled|canceled|interrupted|返回|完成|失败|拒绝|已拒绝|已取消|已中断)$/i.test(receipt.status);
      const audit = e.event_type === 'workflow_tool';
      let step = key && calls.get(key);
      if (!step || (!audit && step.ended && !finished)) {
        step = {kind:'tool', id, receipt:{}, time:e.created_at};
        steps.push(step);
        if (key) calls.set(key,step);
      }
      const prior = step.receipt;
      step.receipt = {...prior, ...receipt, paths: [...new Set([...(prior.paths || []), ...(receipt.paths || [])])]};
      if (!step.receipt.name) step.receipt.name = receipt.op;
      if (audit && prior.name) step.receipt.name = prior.name;
      if (step.ended && !finished) step.receipt.status = prior.status;
      if (!audit && finished) step.ended = true;
    } else if (e.event_type === 'native_approval') {
      const step = {kind:'approval', id, request:e};
      questions.set(id,step);
      steps.push(step);
    } else if (e.event_type === 'native_approval_answer') {
      const step = questions.get(e.refs?.[0]);
      if (step) step.answer = e.text;
    } else {
      steps.push({kind:'progress', id, text:e.text});
    }
  }
  return steps.filter(s => s.kind !== 'text' || cleanStreamText(s.text));
}

export function workerStepsHtml(steps, runId, status) {
  return steps.map(step => {
    if (step.kind === 'text' || step.kind === 'progress') {
      return `<p class="worker-update">${escapeHtml(cleanStreamText(step.text))}</p>`;
    }
    if (step.kind === 'approval') {
      const request = step.request;
      const pending = status === 'running' && (!Object.hasOwn(request, 'native_approval') || request.native_approval?.options?.length);
      const label = step.answer ? `已答复 · 选项 ${step.answer}` : pending ? '等待你确认' : '已失效';
      return `<div class="worker-decision">原生确认 <button type="button" class="btn btn-ghost btn-xs" data-jump-msg="${Number(step.id)}">${escapeHtml(label)} · #${Number(step.id)}</button></div>`;
    }
    const r = step.receipt;
    const parsed = parseToolEvent('',r);
    const hint = r.command || r.title || parsed.paths.join(', ') || Object.values(r.arguments || {}).join(' · ') || r.target || '';
    const paths = parsed.paths.map(p => `<a href="#" class="file-ref-link mono" data-file-path="${escapeHtml(p)}" data-run-id="${Number(runId)}">${escapeHtml(p)}</a>`).join(' ');
    const field = (label,value) => value ? `<div class="worker-field"><span>${label}</span><pre>${escapeHtml(value)}</pre></div>` : '';
    return `<details class="worker-call" data-worker-call="${Number(step.id)}" data-pane-tools-key="call-${Number(runId)}-${Number(step.id)}">
      <summary><span>${escapeHtml(parsed.label)}</span><code>${escapeHtml(hint)}</code><small>${escapeHtml(parsed.status)}</small></summary>
      <div class="worker-call-detail">${field('工具',parsed.op)}${field('操作',r.title)}${field('命令',r.command)}${field('目录',r.cwd)}
        ${paths ? `<div class="worker-field"><span>文件</span><div>${paths}</div></div>` : ''}
        ${r.arguments ? field('参数',JSON.stringify(r.arguments,null,2)) : ''}
        ${Number.isInteger(r.exit_code) ? field('退出码',String(r.exit_code)) : ''}${field('输出摘录',r.output)}</div>
    </details>`;
  }).join('');
}
