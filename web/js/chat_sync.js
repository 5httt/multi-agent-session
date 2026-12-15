// Snapshots own the interval (after, cursor]. SSE may have delivered a newer tail.
export function mergeChatEvents(previous, view, requested = view.after) {
  if (requested && !view.after) return view.events;
  const updates = new Map((view.updates || []).map(e => [e.id, e]));
  const prefix = [], tail = [];
  for (const e of previous) {
    if (e.id <= view.after) prefix.push(updates.get(e.id) || e);
    else if (e.id > view.cursor) tail.push(e);
  }
  return prefix.concat(view.events, tail);
}

export function waitingApprovals(events, runs) {
  const running = new Set(runs.filter(r => r.status === 'running').map(r => r.id));
  if (!running.size) return [];
  const pending = new Map();
  for (const event of events) {
    if (event.visibility === 'private') continue;
    if (event.event_type === 'native_approval' && running.has(event.run_id) && event.native_approval?.options?.length) {
      pending.set(event.id, event);
    } else if (event.event_type === 'native_approval_answer') {
      pending.delete(event.refs?.[0]);
    }
  }
  return [...pending.values()];
}

export function sidebarResults(projects, byProject, folders, search, filter) {
  const terms = search.toLowerCase().trim().split(/\s+/);
  const names = new Map(folders.map(f => [f.id, f.name]));
  const results = [];
  for (const project of projects) {
    const chats = byProject.get(project.id) || [];
    for (const chat of chats.length ? chats : [null]) {
      if (filter === 'busy' && !chat?.busy) continue;
      if (filter === 'attention' && !chat?.attention) continue;
      const text = [project.name, project.path, names.get(project.folder_id), names.get(chat?.folder_id),
        chat?.title, chat?.attention].join(' ').toLowerCase();
      if (terms.every(term => text.includes(term))) results.push({project, chat});
    }
  }
  return results;
}
