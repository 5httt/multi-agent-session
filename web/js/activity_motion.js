import { $, state, storage } from './state.js';

let enabled = false;
let handoff = null;
let lastPulse = -Infinity;
let errorPulse;

export function clearMotion() {
  handoff = null;
  errorPulse?.cancel();
  lastPulse = -Infinity;
  document.querySelectorAll('.activity-trail, .activity-burst').forEach(el => el.remove());
}

export function initActivityMotion() {
  const button = $('btn-motion');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let wanted = storage('workbench.motion') !== 'off';
  function sync() {
    const allowed = wanted && !reduced.matches;
    enabled = allowed && !document.hidden;
    document.documentElement.dataset.motion = enabled ? 'on' : 'off';
    button.setAttribute('aria-pressed', String(allowed));
    button.disabled = reduced.matches;
    button.title = reduced.matches ? '系统已开启减少动态效果' : (wanted ? '关闭协作动效' : '开启协作动效');
    if (!enabled) clearMotion();
  }
  button.onclick = () => {
    wanted = !wanted;
    storage('workbench.motion', wanted ? 'on' : 'off');
    sync();
  };
  document.addEventListener('visibilitychange', sync);
  reduced.addEventListener('change', sync);
  sync();
}

export function nodeActivity(run) {
  if (run.status === 'running') return 'running';
  const reason = run.wait_reason;
  if (run.status !== 'waiting_human' ||
      ['user_pause','draft_applied','merged_paused','paused'].includes(reason?.code)) return 'paused';
  return reason?.severity === 'error' ? 'error' : 'waiting';
}

// Compare consecutive live snapshots only. A vote, a blocked exit and a successful
// worktree task do not by themselves confirm a transition or a local merge.
export function workflowCue(before, run, started = false) {
  if (!run?.id || !['running','completed'].includes(run.status)) return null;
  if (!started && (before?.id !== run.id || before.revision !== run.revision)) return null;
  const prior = before?.entries?.find(e => e.id === before.current_entry_id);
  const current = run.entries?.find(e => e.id === run.current_entry_id);
  if (!current || (!started && !prior)) return null;
  // Several blocks can finish in one SSE batch. Show the last actual crossing
  // into the displayed step, never a shortcut between two nonadjacent nodes.
  const source = run.status === 'completed' ? current : run.entries.at(-2);
  const previous = source && before?.entries?.find(e => e.id === source.id);
  const cue = {};
  if (!started && source?.status === 'completed' && source.route_state === 'traversed' &&
      previous?.route_state !== 'traversed' && source.edge_id && (source.revision == null || source.revision === run.revision)) {
    const edge = run.graph?.edges?.find(e => e.id === source.edge_id && e.source === source.node_id);
    const reached = run.status === 'completed'
      ? run.graph?.nodes?.some(n => n.id === edge?.target && n.kind === 'end') && source.id === current.id
      : source.id !== current.id && edge?.target === current.node_id;
    if (edge && reached) cue.edge = edge.id;
  }
  const updated = prior && run.entries.find(e => e.id === prior.id);
  if (updated?.mode === 'worktree' && updated.merge_commit && !prior.merge_commit) {
    const seats = new Set((updated.tasks || []).filter(t => t.status === 'succeeded').map(t => t.participant_id));
    if (seats.size) Object.assign(cue, {from:updated.node_id, join:[...seats]});
  }
  if (current.mode === 'worktree' && run.status === 'running') {
    const known = new Set(prior?.tasks?.map(t => t.id));
    const seats = (current.tasks || []).filter(t => !known.has(t.id) && ['queued','running'].includes(t.status));
    if (seats.length) Object.assign(cue, {to:current.node_id, split:seats.map(t => t.participant_id)});
  }
  return Object.keys(cue).length ? cue : null;
}

export function observeWorkflow(before, run, started = false) {
  if (!enabled || state.view !== 'chat' || state.workspaceMode === 'chat') return;
  const same = before?.id === run.id && before.revision === run.revision;
  const failed = nodeActivity(run) === 'error';
  const justFailed = same && failed && (nodeActivity(before) !== 'error' ||
    run.current_entry_id !== before.current_entry_id || run.wait_reason?.code !== before.wait_reason?.code);
  if (started || !same || (!failed && !['running','completed'].includes(run.status))) handoff = null;
  const cue = justFailed ? {error:true} : workflowCue(before, run, started);
  if (cue) handoff = {cue, id:run.id, entry:run.current_entry_id, start:performance.now()};
}

function svg(tag, attributes) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, value);
  return el;
}

// A negative delay resumes the same short flight when a streaming update replaces the SVG.
function trail(host, path, color, delay, duration) {
  if (delay <= -duration || !host) return;
  const layer = svg(host instanceof SVGElement ? 'g' : 'svg', {
    class:'activity-trail', 'aria-hidden':'true', fill:'var(--' + color + ')',
  });
  const tail = svg('g', {opacity:0});
  tail.append(svg('circle', {r:9, opacity:.22}));
  for (let i = 4; i >= 0; i--) tail.append(svg('circle', {
    cx:-6*i, r:4-i*.64, opacity:1-i*.19, stroke:'var(--surface)', 'stroke-width':i ? .55 : 1.35,
  }));
  layer.append(tail);
  if (host instanceof SVGElement) host.insertBefore(layer, host.querySelector('.wf-edge-pill'));
  else host.append(layer);
  // Sample in SVG user coordinates so the path follows the same pan, zoom and
  // viewBox as its wire. The browser interpolates without a per-frame JS loop.
  const curve = svg('path', {d:path});
  const length = curve.getTotalLength();
  const steps = Math.min(72, Math.max(12, Math.ceil(length/9)));
  const frames = Array.from({length:steps + 1}, (_, i) => {
    const distance = length * i / steps;
    const p = curve.getPointAtLength(distance);
    const q = curve.getPointAtLength(distance - .5);
    const r = curve.getPointAtLength(distance + .5);
    const angle = Math.atan2(r.y - q.y, r.x - q.x);
    return {transform:`translate(${p.x}px,${p.y}px) rotate(${angle}rad)`,
      opacity:Math.min(1, i * 10/steps, (steps-i) * 10/steps)};
  });
  tail.animate(frames, {duration, delay}).onfinish = () => layer.remove();
  return layer;
}

function seats(root, id, members, joining, delay) {
  const node = root.querySelector('[data-wf-node="' + CSS.escape(id) + '"]');
  const origin = node?.querySelector('.wf-mode-dot');
  if (!origin) return;
  const x = origin.offsetLeft + origin.offsetWidth / 2, y = origin.offsetTop + origin.offsetHeight / 2;
  for (const chip of node.querySelectorAll('[data-motion-seats]')) {
    if (!JSON.parse(chip.dataset.motionSeats).some(seat => members.includes(seat))) continue;
    const tx = chip.offsetLeft + Math.min(14,chip.offsetWidth / 2), ty = chip.offsetTop + chip.offsetHeight / 2;
    const path = joining ? 'M' + tx + ' ' + ty + ' Q' + x + ' ' + ty + ' ' + x + ' ' + y
                         : 'M' + x + ' ' + y + ' Q' + x + ' ' + ty + ' ' + tx + ' ' + ty;
    trail(node, path, joining ? 'ok' : 'gemini', delay, 440);
  }
}

export function paintWorkflowMotion(root, run) {
  if (!enabled) return;
  root.style.setProperty('--orbit-delay', -(performance.now() % 360000) + 'ms');
  if (!handoff || run?.id !== handoff.id || run.current_entry_id !== handoff.entry) return;
  const {cue, start} = handoff;
  let delay = start - performance.now();
  if (delay < -1900) return;
  if (cue.error) {
    // The document timeline can finish a frame before the wall-clock cutoff.
    // Repaint a running pulse on a replaced node, but never restart a finished one.
    if (cue.pulse?.playState === 'finished') return;
    const node = root.querySelector('[data-activity="error"]');
    if (node && delay > -620) {
      errorPulse = node.animate([
        {boxShadow:'0 0 0 2px var(--err)'},
        {boxShadow:'0 0 0 10px transparent'},
      ], {duration:620,delay,easing:'ease-out'});
      cue.pulse = errorPulse;
    }
    return;
  }
  if (cue.join) {
    seats(root, cue.from, cue.join, true, delay);
    delay += 390;
  }
  if (cue.edge) {
    const wire = root.querySelector('[data-wf-taken="' + CSS.escape(cue.edge) + '"]');
    const path = wire?.querySelector('.wf-edge-path');
    if (path) trail(wire, path.getAttribute('d'), wire.hasAttribute('data-return') ? 'warn' : 'ok', delay, 960);
    delay += 910;
  }
  if (cue.split) seats(root, cue.to, cue.split, false, delay);
}

// Keep feedback local to an already visible badge. A hidden seat must not pull
// the user away from an earlier message or reveal a separate private channel.
function center(el) {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const x = r.x + r.width/2, y = r.y + r.height/2;
  if (!r.width || !r.height || !el.contains(document.elementFromPoint(x,y))) return null;
  return {x,y};
}

function badge(seat) {
  if (!seat) return null;
  const id = CSS.escape(seat);
  const find = selector => document.querySelector(selector);
  if (state.workspaceMode === 'code') return center(find('[data-code-pane="' + id + '"] .actor-badge'));
  return center(find('[data-stream-seat="' + id + '"] .actor-badge')) ||
    center(find('[data-quick-stop="' + id + '"]')?.closest('.pill')) ||
    center(find('[data-comp-target="' + id + '"]'));
}

function burst(point, color, size = 18) {
  if (!point) return;
  const canvas = document.createElement('canvas');
  canvas.className = 'activity-burst';
  canvas.setAttribute('aria-hidden','true');
  canvas.width = canvas.height = 144;
  canvas.style.left = point.x - 36 + 'px';
  canvas.style.top = point.y - 36 + 'px';
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.scale(2,2);
  ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--' + color).trim();
  document.body.append(canvas);
  const start = performance.now();
  function paint(now) {
    const t = Math.max(0, (now - start)/620);
    if (!canvas.isConnected || t >= 1) return canvas.remove();
    ctx.clearRect(0,0,72,72);
    ctx.globalAlpha = (1 - t) ** 1.5;
    for (let i=0; i<10; i++) {
      const radius = 7 + (size - 7) * (1-(1-t)**3) * (i%2 ? .66 : 1);
      const angle = i * Math.PI/5 + .24;
      ctx.beginPath();
      ctx.arc(36 + Math.cos(angle)*radius,36 + Math.sin(angle)*radius,1.8-t,0,2*Math.PI);
      ctx.fill();
    }
    requestAnimationFrame(paint);
  }
  requestAnimationFrame(paint);
}

export function completionBurst(box) {
  if (enabled) burst(center(box.querySelector('span')), 'ok', 32);
}

export function activityEvent(event) {
  if (!enabled || state.view !== 'chat' || event.visibility === 'private' || state.workspaceMode === 'workflow') return;
  const type = event.event_type;
  const insertion = type === 'liaison_accepted' || type === 'mention_accepted' || type === 'supplement_delivered';
  const peer = type === 'agent_request' || type === 'agent_reply';
  if (!insertion && !peer) {
    if (event.kind === 'error') burst(badge(event.actor), 'err');
    else if ((event.kind === 'tool' || type === 'member_status' || type === 'workflow_status') &&
             performance.now() - lastPulse >= 1800) {
      lastPulse = performance.now();
      burst(center(document.querySelector('#running-bar .status-dot.ok')), 'gemini');
    }
    return;
  }
  const run = state.chatData?.runs?.find(r => r.id === event.run_id);
  const request = type === 'agent_reply' && state.chatData?.events?.findLast(e =>
    e.event_type === 'agent_request' && e.id === run?.source_id);
  const seat = request?.actor || event.target_agents?.[0] || run?.participant_id || run?.actor || event.actor;
  const to = badge(seat);
  const from = peer ? badge(event.actor) : center($('draft'));
  const tone = peer ? 'violet' : 'gemini';
  if (!to || !from || Math.hypot(to.x-from.x,to.y-from.y) < 24) return burst(to || from, tone);
  const d = 'M' + from.x + ' ' + from.y + ' Q' + (from.x + to.x)/2 + ' ' +
    (Math.min(from.y, to.y) - 20) + ' ' + to.x + ' ' + to.y;
  const flight = trail(document.body, d, tone, 0, 630);
  if (flight && event.id) flight.dataset.receipt = event.id;
}
