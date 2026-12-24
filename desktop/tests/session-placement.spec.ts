import {test, expect, type Page} from '@playwright/test';
import {conversationFixture, mountConversation} from './conversation-fixture.ts';

const path = '/sessions/demo/session-1';
const row = {profile_id:'studio', workspace_id:'design-space', terminal_id:'session-1', window_id:null, source:'persisted'};
const found = {version:1, scope:'configured_profile', host:'demo', session_id:'session-1', profile_id:'studio',
  consistency:'sequential', atomic:false, observed_at:'2026-11-21T16:00:00Z', status:'available', reason:null};
const states = [
  {name:'located', value:{disposition:'located', locations:[row]}, en:'Saved registration', zh:'已儲存的註冊'},
  {name:'several', value:{disposition:'ambiguous', locations:[row,{...row,source:'live',window_id:'detached-1'}]},
    en:'Multiple registrations', zh:'找到多個註冊位置'},
  {name:'unregistered', value:{disposition:'unregistered', locations:[]}, en:'No registration found', zh:'查無註冊'},
  {name:'failure', value:{status:'unavailable', reason:'timeout'}, en:'Locations could not be checked', zh:'無法查詢註冊位置'},
  {name:'unsupported', value:{status:'unsupported', reason:'host_contract_unsupported'}, en:'This host does not support', zh:'此主機不支援'},
  {name:'identifier', value:{status:'unaddressable', reason:'identifier_not_supported'}, en:'This identifier cannot', zh:'此識別碼無法'},
];

async function setup(page: Page, native: boolean, zh = false) {
  const base = conversationFixture();
  const data = {calls:0, gone:false, value:states[0].value as any, hold:false, release:null as null | (()=>void)};
  await page.addInitScript(zh => {
    localStorage.setItem('batc.lang', zh ? 'zh-TW' : 'en');
    localStorage.setItem('batc.session-bat.saved', 'preserve');
  }, zh);
  await mountConversation(page, native, async input => {
    if (input.path === path + '/placement') {
      expect(input.method).toBe('GET');
      expect(input.body == null && input.idempotency_key == null).toBe(true);
      data.calls++;
      const reply = {...found, ...data.value};
      if (reply.status !== 'available') Object.assign(reply, {observed_at:null, atomic:null, consistency:null, disposition:null, locations:null});
      if (data.hold) {data.hold=false; await new Promise<void>(resolve=>{data.release=resolve;});}
      return {status:200, data:reply};
    }
    if (input.path === path && data.gone) return {status:404, data:{error:{code:'NOT_FOUND'}}};
    const out = await base.dispatch(input);
    const feature = {session_placement:{version:1,scope:'configured_profile',focus:false}};
    if (input.path === '/capabilities') out.data = {...out.data,features:feature};
    if (input.path === '/bootstrap') out.data.capabilities = {...out.data.capabilities,features:feature};
    return out;
  });
  await page.goto('/dashboard/#/session/demo/session-1');
  const pane = page.locator('[data-session-placement]');
  const summary = pane.locator('summary');
  const button = pane.getByRole('button', {name:zh?'查詢註冊位置':'Check registration locations', exact:true});
  const open = async () => {
    const results = page.getByRole('button', {name:zh?'成果':'Results', exact:true});
    await expect(page.getByRole('heading', {name:'Review delivery options'})).toBeVisible();
    if (await results.isVisible()) await results.click();
    await expect(summary).toBeVisible();
    await expect(pane).not.toHaveAttribute('open');
    await summary.press('Enter');
    await expect(button).toBeVisible();
  };
  await open();
  expect(data.calls).toBe(0);
  return {base, data, pane, summary, button, open};
}

for (const native of [false,true]) for (const zh of [false,true]) {
  test(`explicit registration states on a narrow screen ${native?'IPC':'HTTP'} ${zh?'zh-TW':'en'}`, async ({page})=>{
    await page.setViewportSize({width:390, height:844});
    const {data, pane, button, base} = await setup(page, native, zh);
    for (const [i,state] of states.entries()) {
      data.value = state.value;
      await button.press('Enter');
      await expect(pane).toContainText(zh?state.zh:state.en);
      await expect(pane).toContainText('studio');
      await expect(pane.locator('time')).toHaveCount(i<3?1:0);
      await expect(pane.locator('[data-registration]')).toHaveCount(i===0?1:i===1?2:0);
      if (i===1) await expect(pane).toContainText(zh?'記憶中的註冊':'In-memory registration');
      await expect(pane.locator('button, a, input, select')).toHaveCount(1);
      expect(data.calls).toBe(i+1);
      expect(await pane.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBe(true);
      if (!native && i<4 && process.env.BATC_PLACEMENT_SHOTS)
        await pane.screenshot({path:`${process.env.BATC_PLACEMENT_SHOTS}/${zh?'zh-TW':'en'}-${state.name}.png`});
    }
    data.value = {disposition:'located',locations:[{...row,workspace_id:'<img src=invalid>'}]};
    await button.click();
    await expect(pane).toContainText('<img src=invalid>');
    await expect(pane.locator('img')).toHaveCount(0);
    expect(await page.evaluate(()=>localStorage.getItem('batc.session-bat.saved'))).toBe('preserve');
    expect(await page.evaluate(()=>JSON.stringify(localStorage))).not.toMatch(/design-space|detached-1|studio|img src/);
    expect(base.data.writes).toEqual([]);
  });
}

for (const event of ['reopen','withdraw','connection']) {
  test(`a delayed registration cannot survive ${event}`, async ({page})=>{
    const {base,data,pane,summary,button,open} = await setup(page, event!=='connection');
    await button.click();
    await expect(pane).toContainText('design-space');
    data.hold=true;
    await button.click();
    await expect.poll(()=>!!data.release).toBe(true);
    await expect(button).toBeDisabled();
    await expect(pane).not.toContainText('design-space');
    if (event==='reopen') {
      await summary.click(); await summary.click();
    } else if (event==='withdraw') {
      data.gone=true; base.data.cursor++;
      await expect(page.locator('[data-session-withdrawn]')).toBeVisible({timeout:10000});
      data.gone=false; base.data.cursor++;
      await expect(page.locator('[data-session-withdrawn]')).toHaveCount(0,{timeout:10000});
      await open();
    } else {
      await page.evaluate(()=>{location.hash='#/settings';});
      await page.getByRole('button',{name:'Disconnect',exact:true}).click();
      base.data.principal='another';
      await page.locator('.connection-token input').fill('fixture-token-two');
      await page.getByRole('button',{name:'Connect',exact:true}).click();
      await expect(page.locator('#live')).toHaveText('Connected');
      await page.evaluate(()=>{location.hash='#/session/demo/session-1';});
      await open();
    }
    expect(data.calls).toBe(2);
    data.value=states[2].value;
    await button.click();
    await expect(pane).toContainText('No registration found');
    data.release!();
    await page.waitForTimeout(150);
    await expect(pane).not.toContainText('design-space');
    await expect(pane).toContainText('No registration found');
    expect(data.calls).toBe(3);
  });
}
