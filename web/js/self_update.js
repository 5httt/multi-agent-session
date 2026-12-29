import { api } from './api.js';
import { storage } from './state.js';

const autoKey = 'workbench.update.auto';
const skippedKey = 'workbench.update.skipped';
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
let active = false;

export function shouldOffer(info, skipped) {
  return info.status === 'update' && info.latest !== skipped;
}

function offer(info) {
  if (active) return;
  active = true;
  const dialog = document.createElement('dialog');
  dialog.className = 'wb-update-dialog';
  dialog.setAttribute('aria-labelledby', 'wb-update-title');
  dialog.innerHTML = `
    <span class="wb-update-label">Agent Workbench</span>
    <h2 id="wb-update-title"></h2>
    <div class="wb-update-notes" tabindex="0"></div>
    <p role="status" aria-live="polite"></p>
    <div class="wb-update-actions">
      <button class="btn btn-ghost" data-skip>跳过此版本</button>
      <button class="btn btn-secondary" data-later autofocus>稍后提醒</button>
      <button class="btn btn-primary" data-apply>备份并更新</button>
    </div>`;
  const get = selector => dialog.querySelector(selector);
  const status = get('p'), later = get('[data-later]'), apply = get('[data-apply]'), skip = get('[data-skip]');
  get('h2').textContent = `更新工作台  v${info.version} → v${info.latest}`;
  get('.wb-update-notes').textContent = (info.notes || '此版本没有附加说明。')
    .replace(/^#{1,6} +/gm, '').replace(/\[([^\]]+)\]\(https?:\/\/[^)]+\)/g, '$1').replace(/[*`]/g, '');
  status.textContent = '先保存编辑内容。任务结束后会自动备份当前存档、更新程序并刷新本页。';
  dialog.onclose = () => { active = false; dialog.remove(); };
  skip.onclick = () => { storage(skippedKey, info.latest); dialog.close(); };
  later.onclick = () => dialog.close();
  dialog.oncancel = event => { if (later.disabled) event.preventDefault(); };
  apply.onclick = async () => {
    apply.disabled = skip.disabled = true;
    try {
      while (dialog.open) {
        later.disabled = true;
        status.textContent = '正在核对版本、下载并校验程序，请保持页面打开…';
        const result = await api.updateWorkbench(info.latest);
        if (result.status === 'busy') {
          status.textContent = '等待任务结束。有待答复或暂停的任务时，可以取消等待，处理后再更新。';
          later.disabled = false;
          later.textContent = '取消等待';
          await wait(4000);
          continue;
        }
        if (result.status !== 'restarting') throw new Error('未能启动更新。');
        status.textContent = '正在备份、验证存档并重启工作台…';
        const until = Date.now() + 180000;
        while (Date.now() < until) {
          await wait(1000);
          const next = await api.workbenchVersion().catch(() => null);
          if (!next || next.boot === result.boot) continue;
          if (next.version !== info.latest) throw new Error('工作台已恢复到原版本，请查看终端中的更新记录。');
          storage(skippedKey, null);
          location.reload();
          return;
        }
        throw new Error('暂未收到启动确认。请查看终端输出，确认服务状态后刷新页面。');
      }
    } catch (err) {
      status.textContent = err.message;
      later.disabled = false;
      later.textContent = '关闭';
      apply.hidden = skip.hidden = true;
    }
  };
  document.body.append(dialog);
  dialog.showModal();
}

export async function checkWorkbenchOnStartup() {
  if (storage(autoKey) === 'off') return;
  try {
    const local = await api.workbenchVersion();
    if (!local.enabled) return;
    const key = 'workbench.update.checked';
    if (storage(key) === local.boot) return;
    const info = await api.checkWorkbench();
    storage(key, local.boot);
    if (storage(autoKey) !== 'off' && shouldOffer(info, storage(skippedKey))) offer(info);
  } catch { /* Offline startup must not interrupt a chat. Manual checks report errors. */ }
}

export async function mountWorkbenchUpdate(root) {
  root.innerHTML = `
    <div class="wb-update-row">
      <strong>工作台 <span data-version></span></strong>
      <label><input type="checkbox" data-auto> 启动时检查更新</label>
      <button class="btn btn-secondary btn-sm" data-check>检查工作台更新</button>
    </div>
    <span role="status" aria-live="polite"></span>`;
  const auto = root.querySelector('[data-auto]'), check = root.querySelector('[data-check]');
  const status = root.querySelector('[role=status]');
  auto.checked = storage(autoKey) !== 'off';
  auto.onchange = () => storage(autoKey, auto.checked ? 'on' : 'off');
  check.onclick = async () => {
    check.disabled = true;
    status.textContent = '正在查询 GitHub 正式版…';
    try {
      const info = await api.checkWorkbench();
      if (!root.isConnected) return;
      status.textContent = info.status === 'update' ? `发现新版 v${info.latest}` :
        info.status === 'current' ? '已是最新正式版' : `当前版本高于正式版 v${info.latest}`;
      if (info.status === 'update') offer(info);
    } catch (error) { status.textContent = error.message; }
    finally { check.disabled = false; }
  };
  try {
    const local = await api.workbenchVersion();
    root.querySelector('[data-version]').textContent = 'v' + local.version;
    check.disabled = !local.enabled;
  } catch (err) { status.textContent = err.message; }
}
