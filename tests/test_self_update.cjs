const { test } = require('node:test');
const assert = require('node:assert/strict');
const { api } = require('../web/js/api.js');
const { shouldOffer, checkWorkbenchOnStartup } = require('../web/js/self_update.js');

test('skip applies only to one release and never prompts for older versions', () => {
  const info = {status:'update', latest:'0.2.4'};
  assert.equal(shouldOffer(info, '0.2.4'), false);
  assert.equal(shouldOffer(info, '0.2.3'), true);
  assert.equal(shouldOffer({...info, status:'newer'}, null), false);
});

test('automatic release checks respect opt out, run once per boot and never install', async t => {
  const saved = Object.getOwnPropertyDescriptor(global, 'localStorage');
  const data = new Map([['workbench.update.auto','off']]);
  Object.defineProperty(global,'localStorage',{configurable:true,value:{
    getItem:k => data.get(k), setItem:(k,v) => data.set(k,v), removeItem:k => data.delete(k),
  }});
  t.after(() => saved ? Object.defineProperty(global,'localStorage',saved) : delete global.localStorage);
  let boot = 'a';
  const local = t.mock.method(api,'workbenchVersion',async () => ({enabled:true,boot}));
  const check = t.mock.method(api,'checkWorkbench',async () => ({status:'current'}));
  const install = t.mock.method(api,'updateWorkbench',async () => {});
  await checkWorkbenchOnStartup();
  assert.equal(local.mock.callCount(),0);
  data.clear();
  await checkWorkbenchOnStartup();
  await checkWorkbenchOnStartup();
  assert.equal(check.mock.callCount(),1);
  boot = 'b';
  check.mock.mockImplementation(async () => { throw new Error('offline'); });
  await checkWorkbenchOnStartup();
  assert.equal(check.mock.callCount(),2);
  assert.equal(install.mock.callCount(),0);
});
