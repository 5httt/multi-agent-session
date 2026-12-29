const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const cfg = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch({channel:'chromium', headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1200,height:760}});
    page.setDefaultTimeout(15000);
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    await page.goto(cfg.url);
    const modal = page.locator('.wb-update-dialog');
    await modal.waitFor();
    assert.match(await modal.innerText(), /9\.9\.9/);
    await modal.locator('[data-skip]').click();
    await page.click('#nav-hub');
    await page.click('[data-hub-tab=downloads]');
    const panel = page.locator('.wb-update');
    await panel.locator('[data-auto]').uncheck();
    await panel.locator('[data-check]').click();
    await modal.waitFor();
    await page.setViewportSize({width:370,height:660});
    assert.ok(await modal.evaluate(el=>el.scrollWidth<=el.clientWidth));
    await page.setViewportSize({width:1200,height:760});
    if (process.env.UPDATE_SCREENSHOT) await page.screenshot({path:process.env.UPDATE_SCREENSHOT});
    const boot = await page.evaluate(async () => (await (await fetch('/api/workbench-update')).json()).boot);
    await Promise.all([page.waitForEvent('load',{timeout:35000}),modal.locator('[data-apply]').click()]);
    const next = await page.evaluate(async () => (await fetch('/api/workbench-update')).json());
    assert.notEqual(next.boot,boot);
    assert.equal(next.version,'9.9.9');
    assert.equal(new URL(page.url()).origin,new URL(cfg.url).origin);
    assert.deepEqual(errors,[]);
  } finally {
    await browser.close();
  }
})().catch(err => {console.error(err);process.exitCode=1;});
