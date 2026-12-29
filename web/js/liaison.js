import {runLabel} from './state.js';

// Explicit @mentions and existing chat controls keep the server's normal routing.
export function recipientMode(state, text) {
  if (state.composerTargets.length) return 'seats';
  if (state.composerMode !== 'soft') return 'all';
  if (/^(?:@|\/(?:权限|原生权限|回答|附言)(?:\s|$)|(?:停止|暂停)$)/u.test(text.trim())) return 'command';
  return state.composerContact === false ? 'all' : 'contact';
}

const validId = id => Number.isSafeInteger(id) && id > 0;

function dispatchIds(ids) {
  if (!Array.isArray(ids)) return '';
  const list = [...new Set(ids.filter(validId))];
  return list.slice(0, 2).map(id => `#${id}`).join('、') + (list.length > 2 ? ` 等 ${list.length} 项` : '');
}

function routeLabel(text) {
  if (typeof text !== 'string') return '';
  const chars = Array.from(text.trim().replace(/\s+/gu, ' '));
  return chars.length > 16 ? chars.slice(0, 15).join('') + '…' : chars.join('');
}

function dispatchStatus(receipt) {
  const {action, target, seq, workflow_id, run_id, jobs, answered_seq, status} = receipt;
  if (status === 'failed') return '';
  if (action === 'answer_question') {
    if (typeof target !== 'string' || !/^[1-9]\d*$/.test(target) || !validId(Number(target))) return '';
    const ids = dispatchIds(receipt.run_ids);
    return `已答复 #${target}` + (ids && status === 'queued' ? ` · 派发 ${ids} 已排队` : '');
  }
  if (action === 'select_route') {
    const states = {running:'运行中', waiting_human:'等待人工', completed:'已完成'};
    if (!validId(workflow_id) || !Object.hasOwn(states, status)) return '';
    const label = routeLabel(receipt.route_label);
    const name = routeLabel(receipt.target_name);
    const choice = label ? `代选「${label}」` + (name ? `→「${name}」` : '') : '已代选去向';
    const ids = Array.isArray(jobs) ? dispatchIds(jobs.map(job => job?.id)) : '';
    return `${choice} · 工作流 #${workflow_id} ${states[status]}` + (ids ? ` · 派发 ${ids}` : '');
  }
  if (validId(answered_seq)) {
    return `已答复 #${answered_seq} 并继续` + (validId(workflow_id) ? ` · 工作流 #${workflow_id}` : '');
  }
  if (action === 'send_message') return `已留言 @${target} · #${seq}`;
  if (action === 'supplement') return `已提交补充 #${seq}`;
  if (validId(run_id)) return `已派发 @${target} · #${run_id}`;
  if (validId(workflow_id)) return `${jobs?.length ? '已派发' : '已提交'} · 工作流 #${workflow_id}`;
  return validId(seq) ? `已提交 · 消息 #${seq}` : '';
}

const directLabels = {queued:'排队中', running:'回复中', waiting_user:'等你回答', completed:'已回复',
  stopping:'停止中', interrupted:'已中断', failed:'未完成', skipped:'已跳过'};

// One public command can reach a live seat and a queued seat at the same time.
export function mentionDeliveries(events, runs, approvals = []) {
  const mentions = new Map();
  const running = new Set(runs.filter(r => r.status === 'running').map(r => r.id));
  const waiting = new Set(approvals.map(e => e.run_id));
  for (const event of events) {
    if (event.visibility === 'private') continue;
    const seat = event.author_id || event.actor;
    const type = event.event_type;
    if (type === 'user_command' && seat === 'user' && event.target_agents?.length) {
      mentions.set(event.id, new Map(event.target_agents.map(id => [id, ''])));
      continue;
    }
    const seats = mentions.get(event.refs?.[0]);
    if (!seats?.has(seat)) continue;
    if (type === 'mention_pending' || type === 'mention_sending') {
      seats.set(seat, running.has(event.run_id) ? '插话中' : '未确认');
    }
    if (type === 'mention_accepted') seats.set(seat, '已插入本轮');
    if (type === 'mention_uncertain') seats.set(seat, '未确认');
    if (type === 'mention_reply') seats.set(seat, '已回复');
  }
  for (const run of runs) {
    if (run.role !== 'direct' || run.visibility === 'private') continue;
    const seats = mentions.get(run.source_id);
    const seat = run.participant_id || run.actor;
    if (seats?.has(seat)) seats.set(seat, waiting.has(run.id) ? '等你授权' : directLabels[run.status] || '未完成');
  }
  return new Map(Array.from(mentions, ([seq, seats]) => [seq, [...seats]]));
}

export function contactDeliveries(events, runs, approvals = []) {
  const waitingForApproval = new Set(approvals.map(e => e.run_id));
  const byId = new Map(runs.map(r => [r.id, r]));
  const byQuestion = new Map(runs.filter(r => r.role === 'direct' && r.visibility !== 'private')
    .map(r => [r.source_id, r]));
  const result = new Map();
  const dispatched = new Map();
  for (const event of events) {
    if (event.event_type === 'liaison_question') {
      const task = byQuestion.get(event.id);
      const waiting = byId.get(event.owner_run_id)?.status === 'running';
      const status = task ? directLabels[task.status] || '未完成' : waiting ? '插话中' : '未确认';
      result.set(event.id, waitingForApproval.has(task?.id) ? '等你授权' : status);
    } else if (event.event_type === 'liaison_dispatch') {
      if (event.visibility === 'private' || (event.tool_receipt?.status && event.tool_receipt.status !== 'completed')) continue;
      const receipt = event.tool_receipt?.result;
      if (receipt?.ok !== true || receipt.error || !validId(receipt.question_id) || receipt.question_id !== event.refs?.[0] ||
          (receipt.seq != null && event.refs[1] != null && receipt.seq !== event.refs[1])) continue;
      const status = dispatchStatus(receipt);
      if (status) dispatched.set(receipt.question_id, status);
    } else if (event.event_type === 'liaison_reply' && event.refs?.length) {
      if (event.file_change_count > 0) result.set(event.refs[0], `本轮变更 ${event.file_change_count} 个文件`);
      else if (!event.run_id) result.set(event.refs[0], '已回复');
    } else if (event.event_type === 'liaison_accepted' || event.event_type === 'liaison_uncertain') {
      result.set(event.refs[0], event.event_type === 'liaison_accepted' ? '已插入本轮' : '未确认');
    }
  }
  // The contact's reply can arrive later, or fail after the team has started.
  for (const [id, status] of dispatched) result.set(id, status);
  return result;
}

export function progressText(data, buffers, approvals = []) {
  const busy = (data?.runs || []).filter(r => r.visibility !== 'private' && r.status === 'running');
  const current = busy.find(r => (r.participant_id || r.actor) === data.chat.liaison) || busy[0];
  if (!current) return '';
  const latest = buffers.get(current.id)?.lastTool;
  // Free-form progress lines can include a command. Only show structured tool metadata.
  const tool = latest?.raw && !Object.hasOwn(latest, 'command') ? null : latest;
  const file = tool?.paths?.[0]?.split(/[\\/]/).pop();
  const seat = current.participant_id || current.actor;
  const step = current.workflow_node_name || runLabel(current);
  const pending = approvals.some(e => e.run_id === current.id);
  return [`@${seat} ${step}`, pending ? '等你授权' : tool?.label || '进行中', file, !pending && tool?.status,
    busy.length > 1 ? `共 ${busy.length} 人进行中` : ''].filter(Boolean).join(' · ');
}
