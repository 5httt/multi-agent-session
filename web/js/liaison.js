import {runLabel} from './state.js';

// Explicit @mentions and existing chat controls keep the server's normal routing.
export function recipientMode(state, text) {
  if (state.composerTargets.length) return 'seats';
  if (state.composerMode !== 'soft') return 'all';
  if (/^(?:@|\/(?:权限|原生权限|回答|附言)(?:\s|$)|(?:停止|暂停)$)/u.test(text.trim())) return 'command';
  return state.composerContact === false ? 'all' : 'contact';
}

export function contactDeliveries(events, runs, approvals = []) {
  const waitingForApproval = new Set(approvals.map(e => e.run_id));
  const byId = new Map(runs.map(r => [r.id, r]));
  const byQuestion = new Map(runs.filter(r => r.role === 'direct' && r.visibility !== 'private')
    .map(r => [r.source_id, r]));
  const labels = {queued:'排队中', running:'回复中', waiting_user:'等你回答', completed:'已回复',
    stopping:'停止中', interrupted:'已中断', failed:'未完成', skipped:'已跳过'};
  const result = new Map();
  const dispatched = new Map();
  for (const event of events) {
    if (event.event_type === 'liaison_question') {
      const task = byQuestion.get(event.id);
      const waiting = byId.get(event.owner_run_id)?.status === 'running';
      const status = task ? labels[task.status] || '未完成' : waiting ? '插话中' : '未确认';
      result.set(event.id, waitingForApproval.has(task?.id) ? '等你授权' : status);
    } else if (event.event_type === 'liaison_dispatch') {
      const receipt = event.tool_receipt?.result;
      if (!receipt?.ok || receipt.question_id !== event.refs?.[0]) continue;
      const {action, target, seq, workflow_id, run_id, jobs} = receipt;
      let status;
      if (action === 'send_message') status = `已留言 @${target} · #${seq}`;
      else if (action === 'supplement') status = `已提交补充 #${seq}`;
      else if (run_id) status = `已派发 @${target} · #${run_id}`;
      else if (workflow_id) status = `${jobs?.length ? '已派发' : '已提交'} · 工作流 #${workflow_id}`;
      else status = `已提交 · 消息 #${seq}`;
      dispatched.set(receipt.question_id, status);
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
