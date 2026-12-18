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

export function entriesByFolder(entries) {
  const groups = new Map();
  for (const entry of entries) {
    const folder = entry.folder_id || null;
    if (!groups.has(folder)) groups.set(folder, []);
    groups.get(folder).push(entry);
  }
  return groups;
}

export function sidebarCounts(byProject) {
  let busy = 0, attention = 0;
  const pending = new Map();
  for (const [id, chats] of byProject) {
    let count = 0;
    for (const chat of chats) {
      if (chat.busy) busy++;
      if (chat.attention) count++;
    }
    attention += count;
    pending.set(id, count);
  }
  return {busy, attention, pending};
}

export function sidebarResults(projects, byProject, folders, search, filter) {
  const terms = search.toLowerCase().match(/\S+/g);
  const names = terms && new Map(folders.map(f => [f.id, f.name]));
  const results = [];
  for (const project of projects) {
    const chats = byProject.get(project.id) || [];
    const fields = terms && [project.name, project.path, names.get(project.folder_id)].join(' ').toLowerCase();
    const remaining = terms?.filter(term => !fields.includes(term));
    for (const chat of chats.length ? chats : [null]) {
      if (filter === 'busy' && !chat?.busy) continue;
      if (filter === 'attention' && !chat?.attention) continue;
      if (remaining?.length) {
        const text = [names.get(chat?.folder_id), chat?.title, chat?.attention].join(' ').toLowerCase();
        if (!remaining.every(term => text.includes(term))) continue;
      }
      results.push({project, chat});
    }
  }
  return results;
}
