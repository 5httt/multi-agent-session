import { api } from './api.js';
import { escapeHtml } from './markdown.js';
import { closeModal, openModal, state, toast } from './state.js';

const CODEX_PRESETS = {
  ask: ['询问我', 'workspace-write', 'on-request', 'user'],
  auto: ['替我审批', 'workspace-write', 'on-request', 'auto_review'],
  full: ['完全访问', 'danger-full-access', 'never', 'user'],
};

export function chooseNativePermissions(seatIds) {
  const ids = [...new Set(seatIds)];
  if (ids.length === 1) { void openNativePermissions(ids[0]); return; }
  if (!ids.length) return;
  openModal(`<div class="modal-head"><h2 class="modal-title">选择要修改权限的席位</h2>
    <button type="button" class="icon-btn" data-close-modal>✕</button></div>
    <div class="modal-body">${ids.map(id => `<button type="button" class="btn btn-secondary" data-seat-permissions="${escapeHtml(id)}">@${escapeHtml(id)}</button>`).join(' ')}</div>`,
    dialog => { dialog.querySelector('[data-close-modal]').onclick = closeModal; });
}

export async function openNativePermissions(seatId) {
  const cid = state.activeChatId;
  let data;
  try {
    data = await api.nativePermissions(cid, seatId);
  } catch (err) {
    toast(err.message);
    return;
  }
  if (cid !== state.activeChatId) return;
  const e = escapeHtml;
  openModal(`
    <div class="modal-head"><h2 class="modal-title">原生权限 · ${e(data.label)} · @${e(seatId)}</h2>
      <button type="button" class="icon-btn" data-close-modal>✕</button></div>
    <form class="modal-body">
      <label class="field-group">修改范围<select name="scope" class="select">
        <option value="seat">本群的这个席位</option><option value="project">本项目使用该 Agent 的席位</option>
      </select></label>
      <div data-permission-fields></div>
      <p class="modal-sub" data-current-mode></p>
    </form>
    <div class="modal-foot"><button type="button" class="btn btn-secondary" data-close-modal>关闭</button>
      <button type="button" class="btn btn-primary" data-save-mode>保存</button></div>`, (dialog) => {
    const form = dialog.querySelector('form');
    const save = dialog.querySelector('[data-save-mode]');
    const fields = form.querySelector('[data-permission-fields]');
    const agy = data.client === 'antigravity';
    const hasPresets = agy && Object.hasOwn(data.modes, 'preset:turbo');
    const modeLabel = agy ? (hasPresets ? '权限预设' : 'CLI 执行模式') : (data.client === 'codex' ? '文件与命令沙箱' : '原生模式');
    const entries = [['mode', modeLabel, data.modes],
                     ['approval', '命令确认策略', data.approvals], ['reviewer', '审批人', data.reviewers || {}]];
    function render() {
      const scope = form.elements.scope.value;
      fields.innerHTML = entries.filter(([key, , options]) => Object.keys(options).length || data[scope][key])
        .map(([key, label, options]) => {
          const value = data[scope][key] || '';
          const stale = value && !Object.hasOwn(options, value);
          const inherit = scope === 'seat' ? '继承项目设置' : (agy ? '跟随 Antigravity CLI 设置' : '跟随原生客户端');
          const option = ([id, name]) => `<option value="${e(id)}" ${value === id ? 'selected' : ''}>${e(name)}</option>`;
          const choices = Object.entries(options);
          const menu = hasPresets && key === 'mode' ?
            choices.filter(([id]) => id.startsWith('preset:')).map(option).join('') +
            `<optgroup label="CLI 执行模式">${choices.filter(([id]) => !id.startsWith('preset:')).map(option).join('')}</optgroup>` :
            choices.map(option).join('');
          return `<label class="field-group">${label}<select name="${key}" class="select">
            <option value="">${inherit}</option>
            ${stale ? `<option value="${e(value)}" selected disabled>${e(value)}（客户端已不提供）</option>` : ''}
            ${menu}
          </select></label>`;
        }).join('');
      if (agy) {
        const selected = form.elements.mode;
        const preview = () => {
          const seatOverride = scope === 'project' && data.seat.mode;
          const effective = seatOverride || selected?.value || (scope === 'seat' && data.project.mode);
          const summary = '本席位下次派发使用' + (effective ? ' ' + (data.modes[effective] || effective) : ' Antigravity CLI 设置');
          dialog.querySelector('[data-current-mode]').textContent = summary +
            (seatOverride ? '。本席位有单独设置，可在席位范围选择「继承项目设置」。' : '') +
            (hasPresets ? '' : '。当前服务只提供执行模式，重启工作台后可选择权限预设。');
        };
        if (selected) selected.onchange = preview;
        preview();
      }
      if (data.client === 'codex') {
        const hasReviewer = Boolean(data.reviewers?.auto_review);
        const legacyLabels = hasReviewer ? {} : {ask: '按需确认（沿用客户端审批人）', auto: '替我审批（服务重启后可用）'};
        const advanced = fields.innerHTML;
        const inherit = scope === 'project' ? '跟随原生客户端' : '继承项目设置';
        fields.innerHTML = `<label class="field-group">Codex 权限模式<select class="select" data-codex-preset>
          <option value="">${inherit}</option>${Object.entries(CODEX_PRESETS).map(([id,[label]]) =>
            `<option value="${id}" ${id === 'auto' && !hasReviewer ? 'disabled' : ''}>${legacyLabels[id] || label}</option>`).join('')}<option value="custom">自定义</option></select></label>
          <details data-mode-details><summary>详细权限</summary>${advanced}</details>`;
        const preset = fields.querySelector('[data-codex-preset]');
        const details = fields.querySelector('details');
        const controls = entries.map(([key]) => form.elements[key]).filter(Boolean);
        const sync = () => {
          const selected = controls.map(el => el.value);
          preset.value = selected.every(v => !v) ? '' :
            Object.entries(CODEX_PRESETS).find(([, row]) => selected.every((v, i) => v === row[i + 1]))?.[0] || 'custom';
        };
        sync();
        details.open = preset.value === 'custom';
        for (const control of controls) control.onchange = sync;
        preset.onchange = () => {
          details.open = preset.value === 'custom';
          if (!details.open) controls.forEach((el, i) => { el.value = CODEX_PRESETS[preset.value]?.[i + 1] || ''; });
        };
      }
      save.hidden = !fields.childElementCount;
      if (!fields.childElementCount) {
        fields.textContent = data.client?.startsWith('acp:') ? '该客户端尚未报告可选模式。' : '此接入没有原生权限模式。';
      }
    }
    dialog.querySelector('[data-current-mode]').textContent = '席位下次派发使用：' +
      (entries.map(([key, , options]) => options[data.effective[key]] || data.effective[key]).filter(Boolean).join(' · ') || '原生客户端设置');
    form.elements.scope.onchange = render;
    dialog.querySelectorAll('[data-close-modal]').forEach(b => b.onclick = closeModal);
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled || cid !== state.activeChatId) return;
      const scope = form.elements.scope.value;
      const patch = { scope, client: data.client, agent_id: data.agent_id };
      for (const [key] of entries) {
        const field = form.elements[key];
        if (field && (field.value || null) !== (data[scope][key] || null)) patch[key] = field.value || null;
      }
      if (!entries.some(([key]) => Object.hasOwn(patch, key))) { closeModal(); return; }
      save.disabled = true;
      try {
        await api.patchNativePermissions(cid, seatId, patch);
        if (form.isConnected) closeModal();
        toast('原生权限已保存，下次派发生效');
      } catch (err) {
        toast(err.message);
        save.disabled = false;
      }
    };
    save.onclick = () => form.requestSubmit();
    render();
  });
}
