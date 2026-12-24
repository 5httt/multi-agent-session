// Limit search to rendered public messages. Never index a private drawer, a draft or a tool payload.
function highlightText(body, term) {
  if (!term || !body || !globalThis.CSS?.highlights) return;
  const offset = body.textContent.toLowerCase().indexOf(term);
  if (offset < 0) return;
  const nodes = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  let pos = 0;
  for (let text = nodes.nextNode(); text; text = nodes.nextNode()) {
    const end = pos + text.length;
    if (pos <= offset && offset < end) range.setStart(text, offset - pos);
    if (offset + term.length <= end) {
      range.setEnd(text, offset + term.length - pos);
      CSS.highlights.set('chat-match', new Highlight(range));
      return range;
    }
    pos = end;
  }
}

export function initTimelineNav($, atLatest, loadHistory) {
  const view = $('scroll-view'), timeline = $('timeline'), jump = $('jump-latest');
  const back = $('back-to-read');
  const toggle = $('btn-find-message'), bar = $('message-find'), input = $('message-query');
  const author = $('message-author'), count = $('message-count');
  const older = $('message-older'), newer = $('message-newer');
  let matches = [], selected = null, rows = [];
  let room, restore, returnPoint, lastRead = 0;

  function clearMatch() {
    selected?.classList.remove('find-current');
    selected = null;
    globalThis.CSS?.highlights?.delete('chat-match');
  }
  function select(index, move) {
    clearMatch();
    older.disabled = newer.disabled = matches.length < 2;
    if (!matches.length) {
      count.textContent = input.value.trim() || author.value ? '无结果' : '';
      return;
    }
    selected = matches[index];
    selected.classList.add('find-current');
    count.textContent = (index + 1) + '/' + matches.length;
    const body = selected.querySelector('.md-body,.error-card-text');
    const range = highlightText(body, input.value.trim().toLowerCase());
    if (!move) return;
    const rect = range?.getBoundingClientRect() || selected.getBoundingClientRect();
    const padding = Math.max(12, (view.clientHeight - rect.height) / 2);
    view.scrollTop += rect.top - view.getBoundingClientRect().top - padding;
  }
  function find(preserve = false) {
    const term = input.value.trim().toLowerCase();
    const byId = /^#\d+$/.test(term);
    matches = !term && !author.value ? [] : rows.filter(row => {
      if (author.value && row.dataset.author !== author.value) return false;
      if (byId) return row.id === 'message-' + term.slice(1);
      return !term || row.querySelector('.md-body,.error-card-text')?.textContent.toLowerCase().includes(term);
    });
    const index = preserve && selected ? matches.findIndex(r => r.id === selected.id) : -1;
    select(index < 0 ? matches.length - 1 : index, !preserve);
  }
  function refreshSearch() {
    const previous = author.value;
    const names = new Map(rows.map(el => [el.dataset.author, el.dataset.authorName]));
    author.replaceChildren(new Option('所有人', ''));
    for (const [id, name] of names) author.add(new Option(name, id));
    if (names.has(previous)) author.value = previous;
    find(true);
  }
  function close() {
    if (bar.hidden) return;
    clearMatch();
    matches = [];
    bar.hidden = true;
    input.value = author.value = '';
    toggle.setAttribute('aria-expanded', 'false');
  }
  function open() {
    bar.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    refreshSearch();
    input.focus();
    input.select();
    const current = room;
    void loadHistory?.({ all: true }).then(() => {
      // refreshSearch keeps the match but does not move the viewport on SSE
      // updates. Finish a search typed while earlier messages were loading.
      if (room === current && !bar.hidden && selected) select(matches.indexOf(selected), true);
    });
  }
  function step(n) {
    if (matches.length) select((matches.indexOf(selected) + n + matches.length) % matches.length, true);
  }
  toggle.onclick = () => bar.hidden ? open() : close();
  $('message-find-close').onclick = close;
  input.oninput = () => find();
  author.onchange = () => find();
  older.onclick = () => step(-1);
  newer.onclick = () => step(1);
  bar.onkeydown = event => {
    if (event.isComposing) return;
    if (event.key === 'Escape') {
      event.stopPropagation();
      event.preventDefault();
      close();
      toggle.focus({preventScroll:true});
    } else if (event.key === 'Enter' && event.target === input) {
      event.preventDefault();
      step(event.shiftKey ? 1 : -1);
    }
  };

  // An element and an offset survive new messages and changes to earlier row heights.
  function anchorHere() {
    const top = view.getBoundingClientRect().top;
    const anchor = rows.find(el => el.getBoundingClientRect().bottom > top) || rows.at(-1);
    return anchor && {id:anchor.id, offset:anchor.getBoundingClientRect().top - top};
  }
  function goBack(point) {
    const anchor = point && rows.find(el => el.id === point.id);
    if (!anchor || !Number.isFinite(point.offset)) return false;
    view.scrollTop += anchor.getBoundingClientRect().top - view.getBoundingClientRect().top - point.offset;
    return true;
  }
  function clearReturn() {
    returnPoint = null;
    back.hidden = true;
  }
  back.onclick = () => {
    goBack(returnPoint);
    clearReturn();
    refresh();
  };
  function follow(seq, focus = false) {
    const el = $('message-' + seq);
    if (!el || !timeline.contains(el)) return false;
    const rect = el.getBoundingClientRect(), viewport = view.getBoundingClientRect();
    if (rect.top < viewport.top || rect.bottom > viewport.bottom) {
      returnPoint = anchorHere();
      back.hidden = !returnPoint;
      view.scrollTop += rect.top - viewport.top - Math.max(12, (viewport.height - rect.height) / 2);
      refresh();
    }
    el.classList.add('highlight');
    setTimeout(() => el.classList.remove('highlight'), 1600);
    if (focus) el.querySelector('.question-reply-input')?.focus();
    return true;
  }
  function remember() {
    if (!room || !view.clientHeight || !rows.length || restore) return;
    const key = 'workbench.read.' + room;
    try {
      if (atLatest()) return sessionStorage.removeItem(key);
      sessionStorage.setItem(key, JSON.stringify({...anchorHere(), lastRead}));
    } catch { /* Browsers may disable storage. */ }
  }
  function switchRoom(id) {
    remember();
    close();
    clearReturn();
    room = id;
    rows = [];
    lastRead = 0;
    restore = null;
    jump.textContent = '↓ 回到最新';
    try { if (room) restore = JSON.parse(sessionStorage.getItem('workbench.read.' + room)); }
    catch { /* Use latest on first open. */ }
  }
  function readLatest() {
    lastRead = Number(rows.at(-1)?.dataset.seq || 0);
    if (!jump.hidden) jump.textContent = '↓ 回到最新';
    jump.hidden = true;
  }
  function refresh() {
    rows = [...timeline.querySelectorAll(':scope > [data-author]')];
    if (!bar.hidden) refreshSearch();
    if (!view.clientHeight) return;
    if (restore) {
      if (goBack(restore)) lastRead = restore.lastRead;
      restore = null;
    }
    if (atLatest()) return readLatest();
    const extra = lastRead ? rows.filter(el => Number(el.dataset.seq) > lastRead).length : 0;
    jump.textContent = extra ? '↓ ' + extra + ' 条新消息' : '↓ 回到最新';
    jump.hidden = false;
  }
  view.addEventListener('scroll', () => {
    if (!view.clientHeight) return;
    if (atLatest()) readLatest();
    else jump.hidden = false;
  }, {passive:true});
  window.addEventListener('pagehide', remember);
  function restoreSeq() {
    const seq = Number(restore?.id?.match?.(/^message-(\d+)$/)?.[1]);
    return Number.isSafeInteger(seq) && seq > 0 ? seq : undefined;
  }
  return {open, close, switchRoom, remember, restoreSeq, refresh, readLatest, follow, clearReturn};
}
