const assert = require('node:assert/strict');

module.exports = async function verifyProjectRules(page, cfg, hold) {
  const open = page.locator('#btn-project-rules');
  const editor = page.locator('#pm-instructions');
  const path = '/api/projects/' + cfg.pid;
  const read = () => page.evaluate(url => fetch(url).then(r => r.json()), path);
  const initial = await read();
  assert.match(await open.innerText(), /公约.*未设置/);
  await page.click('#btn-new-project');
  await page.click('#pm-default-rules');
  await page.waitForFunction(() => document.querySelector('#pm-instructions').value.includes('精准修改'));
  const template = require('node:path').join(__dirname, '..', 'docx', 'AGENTS.md');
  assert.equal(await editor.inputValue(), require('node:fs').readFileSync(template, 'utf8').replace(/\r\n/g, '\n'));
  await page.click('#modal-dialog .modal-foot [data-close-modal]');
  const viewport = page.viewportSize();
  await page.setViewportSize({width:320, height:640});
  await page.fill('#draft', '保留输入框内容');
  await open.click();
  for (const selector of ['.composer-foot', '#pm-rules-form', '#modal-dialog .modal-foot']) {
    assert.ok(await page.locator(selector).evaluate(el => el.scrollWidth <= el.clientWidth + 1), selector);
  }
  await page.click('#pm-disable-rules');
  assert.ok(await page.isEnabled('#pm-submit'));
  assert.match(await page.innerText('.project-rules-hint'), /空的 AGENTS.md/);
  await page.click('#pm-default-rules');
  await page.waitForFunction(() => document.querySelector('#pm-instructions').value.includes('精准修改'));
  assert.match(await editor.inputValue(), /编码前思考[\s\S]*简洁优先[\s\S]*精准修改[\s\S]*测试/);
  await page.click('#pm-use-existing');
  await page.setViewportSize(viewport);
  assert.equal((await read()).instructions, initial.instructions);
  assert.equal(await page.inputValue('#draft'), '保留输入框内容');
  await page.fill('#draft', '');

  await open.click();
  const upload = bytes => page.setInputFiles('#pm-rules-file', {
    name:'AGENTS.md', mimeType:'text/markdown', buffer:Buffer.from(bytes),
  });
  await upload([255, 255]);
  await page.locator('#pm-rules-error').filter({hasText:'UTF-8'}).waitFor();
  assert.equal(await editor.inputValue(), initial.instructions);
  const rules = '# 项目公约\n先写测试，再修改代码。';
  await upload('\uFEFF' + rules);
  await page.waitForFunction(value => document.querySelector('#pm-instructions').value === value, rules);
  assert.equal((await read()).instructions, initial.instructions);
  await page.click('#pm-submit');
  await open.filter({hasText:'已设置'}).waitFor();
  assert.equal((await read()).instructions, rules);
  await open.click();
  assert.equal(await editor.inputValue(), rules);
  await page.fill('#pm-instructions', '手工编辑的公约');
  const changed = await page.evaluate(async url => {
    const {api} = await import('/js/api.js');
    const project = await fetch(url).then(r => r.json());
    return api.updateProject(project.id, {instructions:'另一个窗口的公约', instructions_revision:project.instructions_revision,
      mcp_servers:{fixture:{command:'fixture', args:['argument with spaces']}}});
  }, path);
  await page.click('#pm-submit');
  await page.locator('#pm-rules-error').filter({hasText:'AGENTS.md 已变化'}).waitFor();
  assert.equal(await editor.inputValue(), '手工编辑的公约');
  await page.click('#pm-use-existing');
  assert.equal((await read()).instructions, changed.instructions);
  await page.click('#nav-project-settings');
  assert.equal(await editor.inputValue(), changed.instructions);
  await editor.fill('项目设置里手工提交');
  const saving = page.waitForRequest(req => req.url().endsWith(path) && req.method() === 'PATCH');
  await page.click('#pm-submit');
  assert.deepEqual((await saving).postDataJSON(), {
    instructions:'项目设置里手工提交', instructions_revision:changed.instructions_revision,
  });
  await page.waitForSelector('#modal-backdrop', {state:'hidden'});
  assert.deepEqual((await read()).mcp_servers, changed.mcp_servers);

  // A delayed refresh for the previous chat may not open its editor here.
  const current = await page.getAttribute('[data-open-chat].active', 'data-open-chat');
  const started = hold(), release = hold();
  await page.route('**' + path, async route => {
    const response = await route.fetch();
    started.resolve();
    await release.promise;
    await route.fulfill({response});
  }, {times:1});
  await open.click();
  await started.promise;
  try {
    await page.click('[data-open-chat="' + cfg.room + '"]');
    await page.waitForSelector('#timeline .msg-agent');
  } finally { release.resolve(); }
  await page.waitForSelector('#btn-project-rules:enabled');
  assert.equal(await editor.count(), 0);
  await page.click('[data-open-chat="' + current + '"]');
  await page.waitForSelector('[data-open-tab="flow"]');
  assert.match(await open.innerText(), /公约.*已设置/);
};
