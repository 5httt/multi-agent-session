import { api } from './api.js';
import { escapeHtml } from './markdown.js';
import { $, closeModal, openModal, state, toast } from './state.js';

function rulesLabel(status) {
  if (status === 'configured') return '已设置';
  if (status === 'unreadable') return '读取失败';
  if (status === 'empty') return '已停用';
  return status ? '未设置 · 编码用默认' : '待检查';
}

export function renderRulesButton() {
  const button = $('btn-project-rules');
  button.hidden = !state.activeProjectId;
  const status = state.projectDetails.get(state.activeProjectId)?.instructions_status;
  const label = rulesLabel(status);
  button.dataset.status = status || '';
  button.classList.toggle('has-val', status === 'configured');
  button.textContent = '公约 · ' + label;
  button.title = `项目编码公约 AGENTS.md（可选） · ${label}，点击查看或提交`;
}

export function rulesField(existing, rows = 4) {
  const hint = !existing ? '可跳过。已有项目沿用原公约，未设置时仅编码步骤使用默认公约。'
    : existing.instructions_status === 'configured' ? '已设置。保存新内容将替换项目原有公约。'
    : existing.instructions_status === 'unreadable' ? '无法读取，请在项目目录检查文件和 UTF-8 编码。'
    : existing.instructions_status === 'empty' ? '公约文件为空，已停用默认公约。'
    : '未设置。仅编码步骤使用默认公约，无需写文件。';
  return `<div class="field-group">
    <div class="project-rules-tools">
      <label class="ins-label" for="pm-instructions">编码公约 AGENTS.md（可选）</label>
      <button type="button" class="link-btn" id="pm-default-rules">使用默认公约</button>
      ${['missing','template'].includes(existing?.instructions_status) ? '<button type="button" class="link-btn" id="pm-disable-rules">停用默认公约</button>' : ''}
      <button type="button" class="link-btn" id="pm-pick-rules">选择文件…</button>
    </div>
    <textarea id="pm-instructions" class="textarea" rows="${rows}" placeholder="粘贴编码规范、测试要求等，或选择 UTF-8 Markdown 文件…"></textarea>
    <input type="file" id="pm-rules-file" accept=".md,.txt" hidden />
    <span class="project-rules-hint">${hint}本项目所有群聊共享。</span>
    <div id="pm-rules-error" role="alert" class="form-error" hidden></div>
  </div>`;
}

export function bindRulesField(dialog, existing) {
  const editor = dialog.querySelector('#pm-instructions');
  const file = dialog.querySelector('#pm-rules-file');
  const pick = dialog.querySelector('#pm-pick-rules');
  const preset = dialog.querySelector('#pm-default-rules');
  const error = dialog.querySelector('#pm-rules-error');
  const save = dialog.querySelector('#pm-submit');
  const locked = existing?.instructions_status === 'unreadable';
  editor.value = existing?.instructions || '';
  editor.readOnly = pick.disabled = preset.disabled = locked;
  const disable = dialog.querySelector('#pm-disable-rules');
  const hint = dialog.querySelector('.project-rules-hint');
  const originalHint = hint.textContent;
  let optOut = false;
  const changed = () => !locked && (optOut || editor.value !== (existing?.instructions ?? ''));
  editor.oninput = () => {
    error.hidden = true;
    optOut = false;
    hint.textContent = changed() && !editor.value.trim() ?
      '保存后将清空 AGENTS.md，停用本项目默认公约。' : originalHint;
    if (dialog.querySelector('#pm-rules-form, #wfs-rules')) save.disabled = !changed();
  };
  editor.oninput();
  if (disable) disable.onclick = () => {
    editor.value = '';
    editor.oninput();
    optOut = true;
    hint.textContent = '保存后将写入空的 AGENTS.md，停用本项目默认公约。';
    save.disabled = false;
  };
  const load = async read => {
    const disabled = save.disabled;
    save.disabled = pick.disabled = preset.disabled = editor.readOnly = true;
    if (disable) disable.disabled = true;
    try {
      const text = await read();
      if (!editor.isConnected) return;
      editor.value = text;
      save.disabled = disabled;
      editor.oninput();
      editor.setSelectionRange(0,0);
      editor.focus();
      editor.scrollTop = 0;
    } catch (err) {
      error.textContent = err instanceof TypeError ? '请使用 UTF-8 编码的文本文件。' : err.message;
      error.hidden = false;
      save.disabled = disabled;
    } finally {
      pick.disabled = preset.disabled = editor.readOnly = false;
      if (disable) disable.disabled = false;
    }
  };
  preset.onclick = () => load(async () => (await api.codingConvention()).instructions);
  pick.onclick = () => file.click();
  file.onchange = async () => {
    const selected = file.files[0];
    if (!selected) return;
    file.value = '';
    await load(async () => {
      if (selected.size > 128003) throw new Error('公约最多 32000 字。');
      const text = new TextDecoder('utf-8', {fatal:true}).decode(await selected.arrayBuffer());
      if (!text.trim() || text.includes('\0')) throw new Error('请选择有正文的 Markdown 或文本文件。');
      if ([...text].length > 32000) throw new Error('公约最多 32000 字。');
      return text;
    });
  };
  return () => changed() ? { instructions: editor.value, instructions_revision: existing?.instructions_revision } : {};
}

async function saveRules(project, changes) {
  const updated = await api.updateProject(project.id, changes);
  if (state.projectDetails.get(project.id)?.instructions_revision === project.instructions_revision) {
    state.projectDetails.set(project.id, updated);
  }
  if (project.id === state.activeProjectId) renderRulesButton();
  return updated;
}

// Saving the project convention and starting an execution are separate user actions.
export function bindStartRules(dialog, project) {
  const box = dialog.querySelector('#wfs-rules');
  if (!box || !project) return;
  box.hidden = false;
  box.innerHTML = `<summary>编码公约 · ${rulesLabel(project.instructions_status)}（可选）</summary>
    ${rulesField(project, 5)}
    <button type="button" id="pm-submit" class="btn btn-secondary btn-xs">保存到项目</button>
    <span class="project-rules-hint">仅启动不会保存这里的改动。</span>`;
  const changes = bindRulesField(dialog, project);
  const start = dialog.querySelector('#wfs-submit');
  box.querySelector('#pm-submit').onclick = async () => {
    start.disabled = box.inert = true;
    try {
      const updated = await saveRules(project, changes());
      if (box.isConnected) {
        bindStartRules(dialog, updated);
        box.open = false;
        toast('已保存项目编码公约');
      }
    } catch (err) {
      const error = box.querySelector('#pm-rules-error');
      error.textContent = err.message;
      error.hidden = false;
    } finally {
      start.disabled = box.inert = false;
    }
  };
}

export function openRulesEditor(project) {
  const reuse = project.instructions_status === 'configured' ? '沿用现有公约' : '暂不设置';
  openModal(`
    <div class="modal-head">
      <div>
        <h2 class="modal-title">项目编码公约 · ${escapeHtml(project.name)}</h2>
        <p class="modal-sub">选择文件或模板后可先编辑。保存到项目根目录后，后续派发使用新公约。</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal aria-label="关闭">✕</button>
    </div>
    <form id="pm-rules-form" class="modal-body">${rulesField(project, 10)}</form>
    <div class="modal-foot">
      <button type="button" class="btn btn-secondary" data-close-modal id="pm-use-existing">${reuse}</button>
      <button type="submit" form="pm-rules-form" class="btn btn-primary" id="pm-submit">保存公约</button>
    </div>`, dialog => {
    const changes = bindRulesField(dialog, project);
    const save = dialog.querySelector('#pm-submit');
    const form = dialog.querySelector('#pm-rules-form');
    const error = dialog.querySelector('#pm-rules-error');
    dialog.querySelectorAll('[data-close-modal]').forEach(btn => btn.onclick = closeModal);
    form.onsubmit = async event => {
      event.preventDefault();
      if (save.disabled) return;
      save.disabled = true;
      form.inert = true;
      try {
        await saveRules(project, changes());
        if (form.isConnected) {
          closeModal();
          toast('已保存项目编码公约');
        }
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
        form.inert = false;
        save.disabled = false;
      }
    };
  });
}
