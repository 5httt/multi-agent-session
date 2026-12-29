import {api} from './api.js';

export function loginLink(value) {
  if (typeof value !== 'string') return '';
  try {
    const url = new URL(value);
    if (url.username || url.password) return '';
    const loopback = url.hostname === 'localhost' || url.hostname === '[::1]' || /^127(?:\.\d{1,3}){3}$/.test(url.hostname);
    if (url.protocol === 'https:' || url.protocol === 'http:' && loopback) return url.href;
  } catch { /* No usable authorization link. */ }
  return '';
}

const labels = {
  starting:'正在启动登录…', browser:'请在浏览器中完成授权。',
  device:'请打开授权页，在网页上输入下方的设备码。', waiting:'请粘贴网页返回的授权码。',
  terminal:'选择客户端提供的登录方式。', submitted:'已提交，正在等待客户端确认…',
  cancelling:'正在取消登录…', idle:'本次登录已结束。请查看账号状态。',
};
const keys = {up:'↑', down:'↓', left:'←', right:'→', enter:'确认', tab:'Tab', space:'空格', backspace:'退格'};
const keyEvents = {ArrowUp:'up', ArrowDown:'down', ArrowLeft:'left', ArrowRight:'right', Enter:'enter', Tab:'tab', ' ':'space', Backspace:'backspace'};

// The dialog belongs to one attempt, independently of the hub/editor redraw cycle.
export function openNativeLoginDialog(input) {
  if (!input?.attempt_id) return;
  const id = input.attempt_id;
  const existing = document.getElementById('native-login');
  if (existing?.open) {
    if (existing.dataset.attemptId === id) return;
    existing.removeAttribute('id');
    existing.close();
  }
  const dialog = document.createElement('dialog');
  dialog.id = 'native-login';
  dialog.dataset.attemptId = id;
  dialog.className = 'action-confirm';
  dialog.setAttribute('aria-labelledby', 'login-title');
  dialog.innerHTML = `<form autocomplete="off">
    <div class="modal-head"><h2 class="modal-title" id="login-title"></h2>
      <button type="button" class="btn btn-ghost btn-xs" id="login-close">关闭</button></div>
    <div class="modal-body">
      <div id="login-status" role="status"></div>
      <a id="login-link" target="_blank" rel="noopener noreferrer" class="link-btn" hidden>打开授权页 ↗</a>
      <code id="login-device-code" hidden></code>
      <button type="button" class="link-btn" id="login-manual" hidden>手动输入授权码</button>
      <label class="field-group" id="login-code-field" hidden>授权码
        <input id="login-code" class="input mono" type="password" autocomplete="off" spellcheck="false">
      </label>
      <div id="login-terminal" hidden><pre id="login-menu" tabindex="0" aria-label="客户端菜单" style="max-height:35vh;overflow:auto;white-space:pre-wrap"></pre>
        <div class="seat-action-bar">${Object.entries(keys).map(([key, label]) =>
          `<button type="button" class="btn btn-secondary btn-xs" data-login-key="${key}">${label}</button>`).join('')}</div></div>
      <div id="login-error" role="alert" class="form-error" hidden></div>
    </div>
    <div class="modal-foot"><button type="button" id="login-cancel" class="btn btn-secondary">取消本次登录</button>
      <button type="submit" id="login-submit" class="btn btn-primary" hidden>提交授权码</button></div>
  </form>`;
  const el = name => dialog.querySelector('#login-' + name);
  const code = el('code'), link = el('link'), menu = el('menu'), error = el('error');
  const keyButtons = [...dialog.querySelectorAll('[data-login-key]')];
  let info = {label:input.label,status:'starting'}, manual = false, sending = false, revision = 0, timer;
  function paint() {
    const status = info.status;
    const editable = status === 'waiting' || status === 'browser' && manual;
    el('title').textContent = info.label || input.label || '客户端登录';
    el('status').textContent = labels[status] || labels.idle;
    const href = ['browser','waiting','device'].includes(status) && loginLink(info.login_url);
    if (href) link.href = href;
    else link.removeAttribute('href');
    link.hidden = !href;
    el('device-code').textContent = status === 'device' ? info.device_code || '' : '';
    el('device-code').hidden = !el('device-code').textContent;
    el('manual').hidden = status !== 'browser' || manual;
    el('code-field').hidden = el('submit').hidden = !editable;
    el('submit').disabled = code.disabled = sending || !editable;
    if (!editable) code.value = '';
    el('cancel').disabled = sending || ['idle','cancelling'].includes(status);
    el('terminal').hidden = status !== 'terminal';
    const lines = status === 'terminal' && Array.isArray(info.menu) ? info.menu.join('\n') : '';
    if (menu.textContent !== lines) menu.textContent = lines;
    for (const btn of keyButtons) btn.disabled = status !== 'terminal' || sending;
  }
  function schedule(delay = 1000) {
    clearTimeout(timer);
    if (dialog.open && info.status !== 'idle') timer = setTimeout(refresh, delay);
  }
  async function refresh() {
    const seq = ++revision;
    try {
      const next = await api.loginAttempt(id);
      if (!dialog.open || revision !== seq) return;
      info = next?.attempt_id === id && Object.hasOwn(labels, next.status) ? next : {status:'idle'};
      paint();
    } catch (err) {
      if (!dialog.open || revision !== seq) return;
      if (err.status === 403 || err.status === 404) {
        info = {status:'idle'};
        paint();
        if (err.status === 403) el('status').textContent = '请从服务启动时的工作台链接打开页面，再继续登录。';
      } else el('status').textContent = '暂时无法获取授权信息，正在重试…';
    }
    schedule();
  }
  async function send(body) {
    if (sending || !dialog.open) return;
    sending = true;
    ++revision;
    clearTimeout(timer);
    error.hidden = true;
    try {
      if (body.code) code.value = '';
      // Keep the focused controls mounted while a terminal key is in flight.
      if (!body.key) paint();
      const result = await api.loginAttempt(id, body);
      if (!dialog.open) return;
      if (result.status === 'cancelling' || result.status === 'submitted') info = {status:result.status};
    } catch (err) {
      if (!dialog.open) return;
      error.textContent = err.status === 403 ? '当前页面没有操作此登录的权限。' : '提交失败，请检查登录状态后重试。';
      error.hidden = false;
    } finally {
      sending = false;
      if (dialog.open) { paint(); void refresh(); }
    }
  }
  el('manual').onclick = () => { manual = true; paint(); code.focus(); };
  dialog.querySelector('form').onsubmit = event => {
    event.preventDefault();
    if (code.disabled) return;
    const value = code.value.trim();
    if (value) return send({code:value});
    error.textContent = '请粘贴授权码。'; error.hidden = false; code.focus();
  };
  for (const btn of keyButtons) btn.onclick = () => send({key:btn.dataset.loginKey});
  menu.onkeydown = event => {
    const key = keyEvents[event.key];
    if (key && !event.shiftKey && !event.altKey && !event.ctrlKey && !event.metaKey && info.status === 'terminal') {
      event.preventDefault();
      void send({key});
    }
  };
  el('close').onclick = () => dialog.close();
  el('cancel').onclick = () => send({cancel:true});
  dialog.onclose = () => {
    clearTimeout(timer);
    code.value = ''; link.removeAttribute('href'); el('device-code').textContent = ''; menu.textContent = '';
    dialog.remove();
  };
  document.body.append(dialog);
  dialog.showModal();
  paint();
  void refresh();
}
