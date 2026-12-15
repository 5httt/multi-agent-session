'use strict';

import { api, downloadChunkedFile } from './api.js';
import { escapeHtml } from './markdown.js';
import {
  $,
  closeModal,
  formatBytes,
  isRasterMime,
  openModal,
  state,
  toast,
} from './state.js';

// ==================== LAZY DIRECTORY TREE STATE ====================
const treeState = {
  root: null,
  available: true,
  error: '',
  notice: '',
  expanded: new Set(), // relative path -> expanded
  children: new Map(), // relative path -> entries[]
  loadingPaths: new Set(),
  rootSerial: 0,
};

function clearTreeCache() {
  treeState.expanded.clear();
  treeState.children.clear();
  treeState.loadingPaths.clear();
}

// ==================== CHUNKED ATTACHMENT PREVIEW / DOWNLOAD MODAL ====================
export function openAttachmentPreviewModal({ url, name, mime = 'application/octet-stream', size = null, sha256 = null }) {
  let controller = null;
  let resumeOffset = 0;
  let resumeChunks = [];
  let blobUrl = null;
  let doneBlob = null;

  const cleanup = () => {
    controller?.abort();
    if (blobUrl) {
      URL.revokeObjectURL(blobUrl);
      blobUrl = null;
    }
  };

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">${escapeHtml(name || '资料预览')}</h2>
        <p class="modal-sub mono">${escapeHtml(mime)}${size != null ? ` · ${escapeHtml(formatBytes(size))}` : ''}${
          sha256 ? ` · sha256:${escapeHtml(sha256.slice(0, 12))}` : ''
        }</p>
      </div>
      <button type="button" class="icon-btn" data-close-dl>✕</button>
    </div>
    <div class="modal-body" id="dl-body">
      <div class="dl-progress-box">
        <div class="ins-row">
          <span id="dl-status" class="card-actor-role">准备分段读取…</span>
          <span id="dl-bytes" class="mono" style="font-size:11px;color:var(--text-muted)">0 / ${escapeHtml(
            size != null ? formatBytes(size) : '—',
          )}</span>
        </div>
        <div class="dl-bar"><div id="dl-bar-fill" class="dl-bar-fill" style="width:0%"></div></div>
      </div>
      <div id="dl-error" class="form-error" hidden></div>
      <div id="dl-preview" class="dl-preview" hidden></div>
    </div>
    <div class="modal-foot">
      <span id="dl-verify" class="mono" style="font-size:11px;color:var(--text-muted)"></span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary btn-sm" id="dl-resume" hidden>继续下载</button>
        <a class="btn btn-primary btn-sm" id="dl-save" hidden>保存到本地</a>
        <button type="button" class="btn btn-ghost btn-sm" data-close-dl>关闭</button>
      </div>
    </div>
    `,
    (dialog) => {
      const statusEl = dialog.querySelector('#dl-status');
      const bytesEl = dialog.querySelector('#dl-bytes');
      const fillEl = dialog.querySelector('#dl-bar-fill');
      const errEl = dialog.querySelector('#dl-error');
      const prevEl = dialog.querySelector('#dl-preview');
      const verifyEl = dialog.querySelector('#dl-verify');
      const resumeBtn = dialog.querySelector('#dl-resume');
      const saveLink = dialog.querySelector('#dl-save');

      dialog.querySelectorAll('[data-close-dl]').forEach((b) => {
        b.onclick = () => {
          cleanup();
          closeModal();
        };
      });

      const runDownload = async () => {
        controller?.abort();
        controller = new AbortController();
        errEl.hidden = true;
        resumeBtn.hidden = true;
        statusEl.textContent = resumeOffset ? `正在从 ${formatBytes(resumeOffset)} 续传…` : '正在按 256 KiB 分段读取…';

        const res = await downloadChunkedFile(url, {
          expectedSize: typeof size === 'number' ? size : null,
          expectedSha256: sha256 || null,
          startOffset: resumeOffset,
          chunks: resumeChunks,
          signal: controller.signal,
          onProgress: ({ loaded, total, percent }) => {
            if (!dialog.isConnected) return;
            bytesEl.textContent = `${formatBytes(loaded)} / ${total != null ? formatBytes(total) : '—'}`;
            if (percent != null) fillEl.style.width = `${percent}%`;
          },
        });
        if (!dialog.isConnected) {
          cleanup();
          return;
        }
        if (!res.ok) {
          resumeOffset = res.offset || 0;
          resumeChunks = res.chunks || [];
          statusEl.textContent = res.status === 403 ? '权限不足' : res.status === 410 ? '原件不可用' : '下载已中断';
          errEl.textContent = res.error;
          errEl.hidden = false;
          resumeBtn.hidden = false;
          resumeBtn.textContent = resumeOffset > 0 && res.status !== 410 ? '继续下载' : '重试';
          return;
        }

        fillEl.style.width = '100%';
        bytesEl.textContent = `${formatBytes(res.size)} / ${formatBytes(res.size)}`;
        statusEl.textContent = '读取完成';
        verifyEl.textContent = res.verified
          ? `✓ SHA-256 校验通过 (${res.sha256.slice(0, 12)})`
          : `长度一致 (${formatBytes(res.size)})`;

        doneBlob = new Blob([res.blob], { type: isRasterMime(mime) ? mime : 'application/octet-stream' });
        if (blobUrl) URL.revokeObjectURL(blobUrl);
        blobUrl = URL.createObjectURL(doneBlob);
        saveLink.href = blobUrl;
        saveLink.download = name || 'download';
        saveLink.hidden = false;

        if (isRasterMime(mime)) {
          prevEl.hidden = false;
          prevEl.innerHTML = `<img src="${blobUrl}" alt="${escapeHtml(name)}" />`;
        } else {
          prevEl.hidden = false;
          prevEl.innerHTML = `<div class="fp-state">已完成原件完整性校验，点击下方「保存到本地」下载。</div>`;
        }
      };

      resumeBtn.onclick = () => {
        if (errEl.textContent.includes('校验不符') || errEl.textContent.includes('缺失')) {
          resumeOffset = 0;
          resumeChunks = [];
        }
        void runDownload();
      };
      void runDownload();
    },
  );
}

// ==================== EXPLICIT FORWARD MODAL ====================
export function openForwardModal({
  chatId = state.activeChatId,
  event,
  fromParticipant = null,
  preselectedIds = null,
  onForwarded = async () => {},
}) {
  const participants = state.chatData?.participants || [];
  const attachments = event.attachments || [];
  const seq = event.seq || event.id;
  const preSet = Array.isArray(preselectedIds) && preselectedIds.length ? new Set(preselectedIds) : null;
  let clientReqId = crypto.randomUUID();
  let lastPayloadSig = '';

  openModal(
    `
    <div class="modal-head">
      <div>
        <h2 class="modal-title">转交资料 · 消息 #${seq}</h2>
        <p class="modal-sub">${
          fromParticipant
            ? `来自与 @${escapeHtml(fromParticipant)} 的私聊频道；可仅转交勾选资料并附新说明`
            : '可将选中的资料或整条消息转交给指定席位或全群'
        }</p>
      </div>
      <button type="button" class="icon-btn" data-close-modal>✕</button>
    </div>
    <form id="fwd-form" class="modal-body">
      <div id="fwd-err" class="form-error" hidden></div>
      <div class="field-group">
        <span class="ins-label">选择要转交的内容</span>
        <label class="clean-check">
          <input type="checkbox" id="fwd-whole" ${attachments.length ? '' : 'checked'} />
          <span>转交整条消息（含原正文与全部附件）</span>
        </label>
        <div id="fwd-att-list" class="fwd-att-list">
          ${attachments
            .map(
              (a) => `<label class="order-row" style="cursor:pointer">
                <span style="display:flex;align-items:center;gap:6px;min-width:0">
                  <input type="checkbox" class="fwd-att-chk" value="${escapeHtml(a.id)}" ${!preSet || preSet.has(a.id) ? 'checked' : ''} />
                  <span class="mono" style="font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(
                    a.name,
                  )}</span>
                </span>
                <span class="mono" style="font-size:10.5px;color:var(--text-muted)">${escapeHtml(formatBytes(a.size ?? a.size_bytes))}</span>
              </label>`,
            )
            .join('')}
        </div>
      </div>

      <div class="form-grid-2">
        <div class="field-group">
          <label class="ins-label" for="fwd-vis">目标频道</label>
          <select id="fwd-vis" class="select">
            <option value="directed">指定席位（公开定向）</option>
            <option value="private">指定席位（私聊）</option>
            <option value="public">全群公开</option>
          </select>
        </div>
        <div class="field-group" id="fwd-seat-wrap">
          <label class="ins-label" for="fwd-seat">接收席位</label>
          <select id="fwd-seat" class="select">
            ${participants
              .map(
                (p) =>
                  `<option value="${escapeHtml(p.id)}" ${p.id !== fromParticipant ? '' : ''}>${escapeHtml(
                    p.display_tag,
                  )} (@${escapeHtml(p.id)})</option>`,
              )
              .join('')}
          </select>
        </div>
      </div>

      <div id="fwd-share-confirm-wrap" class="empty-sync-alert" style="margin:0;max-width:none" hidden>
        <label class="clean-check" style="color:var(--text)">
          <input type="checkbox" id="fwd-share-confirm" />
          <span><strong>向项目共享选中资料</strong>：公开到全群后，本项目获授权席位均可按需读取所选私聊资料。</span>
        </label>
      </div>

      <div class="field-group">
        <label class="ins-label" for="fwd-note">附言说明（可选）</label>
        <textarea id="fwd-note" class="textarea" rows="2" placeholder="说明需要对方查看哪些细节…"></textarea>
      </div>
    </form>
    <div class="modal-foot">
      <span class="card-actor-role">沿用项目席位资料授权</span>
      <div style="display:flex;gap:8px">
        <button type="button" class="btn btn-secondary" data-close-modal>取消</button>
        <button type="submit" form="fwd-form" class="btn btn-primary" id="fwd-submit">确认转交</button>
      </div>
    </div>
    `,
    (dialog) => {
      dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
      const wholeChk = dialog.querySelector('#fwd-whole');
      const attList = dialog.querySelector('#fwd-att-list');
      const visSel = dialog.querySelector('#fwd-vis');
      const seatWrap = dialog.querySelector('#fwd-seat-wrap');
      const seatSel = dialog.querySelector('#fwd-seat');
      const shareWrap = dialog.querySelector('#fwd-share-confirm-wrap');
      const shareChk = dialog.querySelector('#fwd-share-confirm');
      const errBox = dialog.querySelector('#fwd-err');
      const submitBtn = dialog.querySelector('#fwd-submit');

      // Prefer selecting a different seat by default when forwarding from private
      const altSeat = participants.find((p) => p.id !== fromParticipant);
      if (altSeat) seatSel.value = altSeat.id;

      const syncUi = () => {
        const isPublic = visSel.value === 'public';
        seatWrap.hidden = isPublic;
        attList.style.opacity = wholeChk.checked ? '0.5' : '1';
        attList.querySelectorAll('.fwd-att-chk').forEach((c) => (c.disabled = wholeChk.checked));
        const needsShareConfirm = Boolean(fromParticipant && isPublic);
        shareWrap.hidden = !needsShareConfirm;
        if (!needsShareConfirm) shareChk.checked = false;
      };
      wholeChk.onchange = syncUi;
      visSel.onchange = syncUi;
      syncUi();

      dialog.querySelector('#fwd-form').onsubmit = async (e) => {
        e.preventDefault();
        errBox.hidden = true;
        const vis = visSel.value;
        if (fromParticipant && vis === 'public' && !shareChk.checked) {
          errBox.textContent = '将私聊资料公开到全群前，请先勾选「向项目共享选中资料」。';
          errBox.hidden = false;
          return;
        }
        const chosen = [...dialog.querySelectorAll('.fwd-att-chk:checked')].map((c) => c.value);
        if (!wholeChk.checked && attachments.length && !chosen.length) {
          errBox.textContent = '请至少勾选一个要转交的资料，或勾选「转交整条消息」。';
          errBox.hidden = false;
          return;
        }
        const payload = {
          visibility: vis,
          text: dialog.querySelector('#fwd-note').value.trim(),
        };
        if (vis !== 'public') payload.targets = [seatSel.value];
        if (fromParticipant) payload.from_participant = fromParticipant;
        if (!wholeChk.checked) payload.attachment_ids = chosen;

        const sig = JSON.stringify(payload);
        if (sig !== lastPayloadSig) {
          lastPayloadSig = sig;
          clientReqId = crypto.randomUUID();
        }
        payload.client_request_id = clientReqId;

        submitBtn.disabled = true;
        try {
          await api.forwardEvent(chatId, seq, payload);
          closeModal();
          toast('已转交资料');
          await onForwarded();
        } catch (err) {
          errBox.textContent = err.message;
          errBox.hidden = false;
          submitBtn.disabled = false;
        }
      };
    },
  );
}

// ==================== PROJECT FILE LIBRARY & SEAT ACCESS MODAL ====================
export async function openProjectLibraryModal(pid, { initialTab = 'files', onPickForChat = null } = {}) {
  const proj = state.projectDetails.get(pid) || state.projects.find((p) => p.id === pid);
  if (!proj) return;

  let activeTab = initialTab;
  let page = 1;
  let filesResp = null;
  let accessData = null;
  let savedAccess = null;
  let chatSeats = []; // [{ chatId, title, seats: [{id, display_tag}] }]
  let selectedSet = new Set(); // `${chat_id}\0${participant_id}`
  let accessMode = 'all';
  let errorMsg = '';

  const loadFiles = async (p = page) => {
    page = p;
    filesResp = await api.listProjectLibraryFiles(pid, page);
  };

  const loadAccess = async () => {
    const [acc, chatsListing] = await Promise.all([
      api.getProjectLibraryAccess(pid),
      api.listChats(pid).catch(() => ({ chats: state.projectChats.get(pid) || [] })),
    ]);
    accessData = acc;
    savedAccess = JSON.parse(JSON.stringify(acc));
    accessMode = acc.mode || 'all';
    selectedSet = new Set((acc.seats || []).map((s) => `${s.chat_id}\0${s.participant_id}`));
    const chats = (chatsListing.chats || []).filter((c) => !c.library_deleting);
    chatSeats = await Promise.all(
      chats.map(async (c) => {
        try {
          const res = await api.listParticipants(c.id);
          return { chatId: c.id, title: c.title || '未命名群聊', seats: res.participants || [] };
        } catch {
          return { chatId: c.id, title: c.title || '未命名群聊', seats: [] };
        }
      }),
    );
  };

  const render = () => {
    openModal(
      `
      <div class="modal-head">
        <div>
          <h2 class="modal-title">项目资料库 · ${escapeHtml(proj.name)}</h2>
          <p class="modal-sub">本项目内各群共享公共资料，可统一上传并按「群聊 + 席位」精细授权</p>
        </div>
        <button type="button" class="icon-btn" data-close-modal>✕</button>
      </div>
      <div class="modal-body">
        <div class="segmented" style="align-self:flex-start">
          <button type="button" class="seg-btn${activeTab === 'files' ? ' active' : ''}" data-pl-tab="files">项目资料</button>
          <button type="button" class="seg-btn${activeTab === 'access' ? ' active' : ''}" data-pl-tab="access">席位读取权限</button>
        </div>
        <div id="pl-err" class="form-error" ${errorMsg ? '' : 'hidden'}>${escapeHtml(errorMsg)}</div>
        ${
          activeTab === 'files'
            ? `
              <form id="pl-upload-form" class="pl-upload-bar">
                <input id="pl-folder" class="input" type="text" placeholder="相对子目录（可选，如 设计/原稿）" />
                <input id="pl-file-in" type="file" multiple hidden />
                <button type="button" class="btn btn-primary btn-sm" id="pl-upload-btn">上传资料</button>
              </form>
              <div class="candidate-list">
                ${
                  (filesResp?.files || []).length
                    ? filesResp.files
                        .map(
                          (f) => `<div class="candidate-row" style="padding:8px 12px">
                            <div style="min-width:0;flex:1">
                              <div class="card-actor-name mono" style="font-size:12px">${escapeHtml(f.name)}</div>
                              <div class="card-actor-role mono">${escapeHtml(formatBytes(f.size))} · ${escapeHtml(
                                f.mime,
                              )} · id:${escapeHtml(f.id.slice(0, 8))}</div>
                            </div>
                            <div style="display:flex;gap:5px;flex-shrink:0">
                              ${
                                onPickForChat
                                  ? `<button type="button" class="btn btn-primary btn-xs" data-pl-pick="${escapeHtml(
                                      f.id,
                                    )}">引用到消息</button>`
                                  : ''
                              }
                              <button type="button" class="btn btn-secondary btn-xs" data-pl-dl="${escapeHtml(
                                f.id,
                              )}">预览 / 下载</button>
                            </div>
                          </div>`,
                        )
                        .join('')
                    : `<div class="candidate-row" style="color:var(--text-muted);font-size:12px">该项目资料库暂无公共文件。</div>`
                }
              </div>
              <div class="ins-row">
                <span class="card-actor-role">第 ${page} 页</span>
                <div style="display:flex;gap:6px">
                  <button type="button" class="btn btn-secondary btn-xs" id="pl-prev" ${page <= 1 ? 'disabled' : ''}>上一页</button>
                  <button type="button" class="btn btn-secondary btn-xs" id="pl-next" ${!filesResp?.next_page ? 'disabled' : ''}>下一页</button>
                </div>
              </div>
            `
            : `
              <div class="field-group">
                <span class="ins-label">哪些席位可查询与分段读取本项目资料</span>
                <div class="segmented" style="align-self:flex-start">
                  <button type="button" class="seg-btn${accessMode === 'all' ? ' active' : ''}" data-acc-mode="all">全部席位</button>
                  <button type="button" class="seg-btn${accessMode === 'selected' ? ' active' : ''}" data-acc-mode="selected">指定席位</button>
                </div>
              </div>
              ${
                accessMode === 'all'
                  ? `<div class="card-actor-role">当前项目内全部群聊的席位均可按需读取可见资料。</div>`
                  : `<div class="pl-access-groups">
                      ${
                        chatSeats.length
                          ? chatSeats
                              .map(
                                (g) => `<div class="card" style="gap:6px">
                                  <div class="ins-label">${escapeHtml(g.title)} <span class="mono" style="font-weight:400">(${escapeHtml(
                                    g.chatId.slice(0, 6),
                                  )})</span></div>
                                  <div style="display:flex;flex-wrap:wrap;gap:8px">
                                    ${g.seats
                                      .map((s) => {
                                        const k = `${g.chatId}\0${s.id}`;
                                        return `<label class="clean-check">
                                          <input type="checkbox" class="pl-seat-chk" data-chat="${escapeHtml(
                                            g.chatId,
                                          )}" data-seat="${escapeHtml(s.id)}" ${selectedSet.has(k) ? 'checked' : ''} />
                                          <span>${escapeHtml(s.display_tag)} <span class="mono" style="font-size:10.5px;color:var(--text-muted)">@${escapeHtml(
                                            s.id,
                                          )}</span></span>
                                        </label>`;
                                      })
                                      .join('')}
                                  </div>
                                </div>`,
                              )
                              .join('')
                          : `<div class="card-actor-role">该项目暂无群聊。空名单仅允许本机操作者访问资料库。</div>`
                      }
                      <div class="card-actor-role">留空所有勾选则仅允许工作台操作者使用，所有 Agent 均无权读取。</div>
                    </div>`
              }
              <div>
                <button type="button" class="btn btn-primary btn-sm" id="pl-save-access">保存权限设置</button>
              </div>
            `
        }
      </div>
      <div class="modal-foot">
        <span class="card-actor-role">权限变更从 Agent 下一次分段请求立即生效</span>
        <button type="button" class="btn btn-secondary" data-close-modal>关闭</button>
      </div>
      `,
      (dialog) => {
        dialog.querySelectorAll('[data-close-modal]').forEach((b) => (b.onclick = closeModal));
        dialog.querySelectorAll('[data-pl-tab]').forEach((b) => {
          b.onclick = async () => {
            activeTab = b.dataset.plTab;
            errorMsg = '';
            try {
              if (activeTab === 'files' && !filesResp) await loadFiles(1);
              if (activeTab === 'access' && !accessData) await loadAccess();
            } catch (err) {
              errorMsg = err.message;
            }
            render();
          };
        });

        // Files tab bindings
        const fileIn = dialog.querySelector('#pl-file-in');
        dialog.querySelector('#pl-upload-btn')?.addEventListener('click', () => fileIn?.click());
        fileIn?.addEventListener('change', async () => {
          const files = [...(fileIn.files || [])];
          if (!files.length) return;
          const folder = dialog.querySelector('#pl-folder')?.value.trim() || '';
          const btn = dialog.querySelector('#pl-upload-btn');
          btn.disabled = true;
          btn.textContent = '上传中…';
          errorMsg = '';
          try {
            for (const f of files) {
              await api.uploadProjectLibraryFile(pid, f, { name: f.name, folder });
            }
            clearTreeCache();
            await loadFiles(1);
            toast(`已上传 ${files.length} 个文件到项目资料库`);
          } catch (err) {
            errorMsg = err.message;
          } finally {
            render();
          }
        });
        dialog.querySelector('#pl-prev')?.addEventListener('click', async () => {
          if (page > 1) {
            try {
              await loadFiles(page - 1);
            } catch (err) {
              errorMsg = err.message;
            }
            render();
          }
        });
        dialog.querySelector('#pl-next')?.addEventListener('click', async () => {
          if (filesResp?.next_page) {
            try {
              await loadFiles(filesResp.next_page);
            } catch (err) {
              errorMsg = err.message;
            }
            render();
          }
        });
        dialog.querySelectorAll('[data-pl-pick]').forEach((b) => {
          b.onclick = () => {
            const f = (filesResp?.files || []).find((x) => x.id === b.dataset.plPick);
            if (f && onPickForChat) {
              onPickForChat({ ...f, fromLibrary: true });
              closeModal();
            }
          };
        });
        dialog.querySelectorAll('[data-pl-dl]').forEach((b) => {
          b.onclick = () => {
            const f = (filesResp?.files || []).find((x) => x.id === b.dataset.plDl);
            if (!f) return;
            openAttachmentPreviewModal({
              url: api.projectLibraryFileUrl(pid, f.id),
              name: f.name,
              mime: f.mime,
              size: f.size,
              sha256: f.sha256,
            });
          };
        });

        // Access tab bindings
        dialog.querySelectorAll('[data-acc-mode]').forEach((b) => {
          b.onclick = () => {
            accessMode = b.dataset.accMode;
            render();
          };
        });
        dialog.querySelectorAll('.pl-seat-chk').forEach((chk) => {
          chk.onchange = () => {
            const k = `${chk.dataset.chat}\0${chk.dataset.seat}`;
            if (chk.checked) selectedSet.add(k);
            else selectedSet.delete(k);
          };
        });
        dialog.querySelector('#pl-save-access')?.addEventListener('click', async (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          errorMsg = '';
          const payload =
            accessMode === 'all'
              ? { mode: 'all', seats: [] }
              : {
                  mode: 'selected',
                  seats: [...selectedSet].map((k) => {
                    const [chat_id, participant_id] = k.split('\0');
                    return { chat_id, participant_id };
                  }),
                };
          try {
            const updated = await api.patchProjectLibraryAccess(pid, payload);
            accessData = updated;
            savedAccess = JSON.parse(JSON.stringify(updated));
            accessMode = updated.mode;
            selectedSet = new Set((updated.seats || []).map((s) => `${s.chat_id}\0${s.participant_id}`));
            toast('项目资料库权限已保存');
          } catch (err) {
            // Restore previously saved state on failure
            if (savedAccess) {
              accessMode = savedAccess.mode;
              selectedSet = new Set((savedAccess.seats || []).map((s) => `${s.chat_id}\0${s.participant_id}`));
            }
            errorMsg = err.message;
          } finally {
            render();
          }
        });
      },
    );
  };

  try {
    if (activeTab === 'access') await loadAccess();
    else await loadFiles(1);
  } catch (err) {
    errorMsg = err.message;
  }
  render();
}

// ==================== WORKBENCH LIBRARY HUB TAB (ROOT + LAZY TREE) ====================
async function loadRootAndTopTree(body) {
  const serial = ++treeState.rootSerial;
  treeState.error = '';
  try {
    const rootInfo = await api.getLibraryRoot();
    if (serial !== treeState.rootSerial) return;
    treeState.root = rootInfo.path;
    treeState.available = Boolean(rootInfo.available);
    state.libraryRoot = rootInfo;
    clearTreeCache();
    if (treeState.available) {
      const top = await api.getLibraryTree({ path: '' });
      if (serial !== treeState.rootSerial || top.root !== treeState.root) return;
      treeState.children.set('', top.entries || []);
    }
  } catch (err) {
    if (serial !== treeState.rootSerial) return;
    treeState.error = err.message;
  }
  drawLibraryHubBody(body);
}

async function expandTreeFolder(body, relPath) {
  if (treeState.expanded.has(relPath)) {
    treeState.expanded.delete(relPath);
    drawLibraryHubBody(body);
    return;
  }
  treeState.expanded.add(relPath);
  if (treeState.children.has(relPath)) {
    drawLibraryHubBody(body);
    return;
  }
  const activeRoot = treeState.root;
  const serial = treeState.rootSerial;
  treeState.loadingPaths.add(relPath);
  drawLibraryHubBody(body);
  try {
    const res = await api.getLibraryTree({ path: relPath, root: activeRoot });
    if (serial !== treeState.rootSerial || res.root !== treeState.root) return;
    treeState.children.set(relPath, res.entries || []);
  } catch (err) {
    if (serial !== treeState.rootSerial) return;
    treeState.expanded.delete(relPath);
    if (err.status === 409) {
      toast('资料根目录已切换，正在重新加载…');
      await loadRootAndTopTree(body);
      return;
    }
    toast(err.message);
  } finally {
    treeState.loadingPaths.delete(relPath);
    drawLibraryHubBody(body);
  }
}

function renderTreeNodes(relPath, depth = 0, projectId = null) {
  const entries = treeState.children.get(relPath);
  if (!entries) {
    return treeState.loadingPaths.has(relPath)
      ? `<div class="lib-tree-empty" style="padding-left:${depth * 18 + 12}px">加载中…</div>`
      : '';
  }
  if (!entries.length) {
    return `<div class="lib-tree-empty" style="padding-left:${depth * 18 + 12}px">（空目录）</div>`;
  }
  return entries
    .map((entry) => {
      const pad = depth * 18 + 10;
      if (entry.kind === 'directory') {
        const isOpen = treeState.expanded.has(entry.path);
        const childPid = entry.project_id || projectId;
        const label = entry.project_name
          ? `${escapeHtml(entry.project_name)} <span class="mono" style="font-size:10.5px;color:var(--text-muted)">(${escapeHtml(
              entry.project_id.slice(0, 8),
            )})</span>`
          : escapeHtml(entry.name);
        return `
          <div class="lib-tree-row" style="padding-left:${pad}px">
            <button type="button" class="lib-tree-btn" data-lib-dir="${escapeHtml(entry.path)}">
              <span class="lib-tree-chev">${isOpen ? '▾' : '▸'}</span>
              <span>📁</span>
              <span class="lib-tree-name">${label}</span>
            </button>
            ${
              entry.project_id
                ? `<button type="button" class="btn btn-ghost btn-xs" data-lib-proj="${escapeHtml(entry.project_id)}">管理与授权</button>`
                : ''
            }
          </div>
          ${isOpen ? renderTreeNodes(entry.path, depth + 1, childPid) : ''}
        `;
      }
      if (entry.source === 'library' && projectId) {
        return `
          <div class="lib-tree-row" style="padding-left:${pad + 14}px">
            <button type="button" class="lib-tree-btn" data-lib-file="${escapeHtml(entry.id)}" data-lib-pid="${escapeHtml(
              projectId,
            )}" data-lib-name="${escapeHtml(entry.name)}" data-lib-mime="${escapeHtml(
              entry.mime || 'application/octet-stream',
            )}" data-lib-size="${entry.size ?? ''}">
              <span>📄</span>
              <span class="lib-tree-name mono">${escapeHtml(entry.name)}</span>
              <span class="pill">资料库</span>
              <span class="mono" style="font-size:10.5px;color:var(--text-muted)">${escapeHtml(formatBytes(entry.size))}</span>
            </button>
          </div>
        `;
      }
      return `
        <div class="lib-tree-row muted" style="padding-left:${pad + 14}px">
          <span class="lib-tree-btn" style="cursor:default">
            <span>📄</span>
            <span class="lib-tree-name mono">${escapeHtml(entry.name)}</span>
            <span class="pill">磁盘文件</span>
          </span>
        </div>
      `;
    })
    .join('');
}

function drawLibraryHubBody(body) {
  if (!body || state.hubTab !== 'library' || state.view !== 'hub') return;
  const activeProj = state.projects.find((p) => p.id === state.activeProjectId) || state.projects[0] || null;
  body.innerHTML = `
    <div class="hub-wrap">
      <section>
        <div class="hub-sec-head">
          <h2>资料根文件夹</h2>
          <span style="font-size:11.5px;color:var(--text-muted)">每个项目的文件分段保存在 &lt;根目录&gt;/&lt;项目ID&gt;/files.sqlite3</span>
        </div>
        <div class="hub-card">
          ${treeState.error ? `<div class="form-error">${escapeHtml(treeState.error)}</div>` : ''}
          ${
            treeState.notice
              ? `<div class="pill stance-propose" style="align-self:flex-start">${escapeHtml(treeState.notice)}</div>`
              : ''
          }
          <div class="card-head">
            <div style="min-width:0;flex:1">
              <div class="card-actor-name">当前存储根路径</div>
              <div class="path-box" style="margin-top:6px">${escapeHtml(treeState.root || '未读取')}</div>
            </div>
            <span class="sync-badge ${treeState.available ? 'ready' : 'err'}">${treeState.available ? '可用' : '盘符不可用'}</span>
          </div>
          <div class="seat-action-bar">
            <button type="button" class="btn btn-primary btn-xs" id="lib-pick-root">选择根文件夹…</button>
            <button type="button" class="btn btn-secondary btn-xs" id="lib-refresh-root">刷新目录树</button>
            ${
              activeProj
                ? `<button type="button" class="btn btn-secondary btn-xs" id="lib-open-active-proj">打开「${escapeHtml(
                    activeProj.name,
                  )}」资料与授权</button>`
                : ''
            }
          </div>
        </div>
      </section>

      <section>
        <div class="hub-sec-head">
          <h2>资料根目录树（逐层懒加载）</h2>
          <span style="font-size:11.5px;color:var(--text-muted)">点击资料库文件可按 256 KiB 分段预览或下载</span>
        </div>
        <div class="candidate-list lib-tree-box">
          ${
            treeState.available
              ? renderTreeNodes('', 0, null) || `<div class="candidate-row" style="color:var(--text-muted)">正在加载根目录…</div>`
              : `<div class="candidate-row" style="color:var(--text-muted)">当前根路径不可用，请检查磁盘或重新选择根文件夹。</div>`
          }
        </div>
      </section>
    </div>
  `;

  body.querySelector('#lib-refresh-root').onclick = () => void loadRootAndTopTree(body);
  body.querySelector('#lib-open-active-proj')?.addEventListener('click', () => {
    if (activeProj) void openProjectLibraryModal(activeProj.id);
  });
  body.querySelector('#lib-pick-root').onclick = async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    try {
      const { path } = await api.pickFolder('library', treeState.root || '');
      if (!path) return;
      await api.setLibraryRoot(path);
      treeState.notice = '新上传的资料存入此位置，旧资料留在原处';
      toast(treeState.notice);
      await loadRootAndTopTree(body);
    } catch (err) {
      toast(err.message);
    } finally {
      btn.disabled = false;
    }
  };
  body.querySelectorAll('[data-lib-dir]').forEach((b) => {
    b.onclick = () => void expandTreeFolder(body, b.dataset.libDir);
  });
  body.querySelectorAll('[data-lib-proj]').forEach((b) => {
    b.onclick = () => void openProjectLibraryModal(b.dataset.libProj);
  });
  body.querySelectorAll('[data-lib-file]').forEach((b) => {
    b.onclick = () => {
      openAttachmentPreviewModal({
        url: api.projectLibraryFileUrl(b.dataset.libPid, b.dataset.libFile),
        name: b.dataset.libName,
        mime: b.dataset.libMime,
        size: b.dataset.libSize ? Number(b.dataset.libSize) : null,
      });
    };
  });
}

export function renderLibraryHubTab(body) {
  if (!treeState.root && !treeState.error) {
    body.innerHTML = `<div class="hub-wrap"><div class="hub-card" style="text-align:center;color:var(--text-muted)">正在读取资料根目录…</div></div>`;
    void loadRootAndTopTree(body);
    return;
  }
  drawLibraryHubBody(body);
}
