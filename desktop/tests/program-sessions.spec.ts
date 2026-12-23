import {expect, test} from '@playwright/test';
import {startFixture, openStart, chooseWorkspace} from './session-start-fixture';
import {publishedFixture, openPublished, previewPublished} from './repository-start-fixture';
import {orchestrationFixture, openOrchestration, chooseTarget, fillOrchestration} from './orchestration-fixture';

for (const flow of ['session', 'repository', 'items']) test(`Grok survives ${flow} draft and accepted reload`, async ({page}) => {
  const state = flow === 'session' ? await startFixture(page, false)
    : flow === 'repository' ? await publishedFixture(page, false) : await orchestrationFixture(page, false);
  const form = flow === 'session' ? await openStart(page)
    : flow === 'repository' ? await openPublished(page) : await openOrchestration(page, flow);
  const agent = form.getByLabel('Agent', {exact:true});
  await expect(agent.locator('option[value=grok]')).toHaveText('Grok (preview)');
  await agent.selectOption('grok');
  await page.reload();
  await expect(agent).toHaveValue('grok');
  if (flow === 'session') await chooseWorkspace(page);
  else if (flow === 'repository') await previewPublished(page);
  else {
    await chooseTarget(form, flow);
    await fillOrchestration(form, flow);
  }
  await form.locator('button.primary').click();
  await expect.poll(() => state.posts[0]?.body.params.agent).toBe('grok');
  await expect(agent).toBeDisabled();
  await page.reload();
  await expect(agent).toHaveValue('grok');
  await expect(agent).toBeDisabled();
  expect(state.posts).toHaveLength(1);
});

test('Antigravity sessions allow relay and stay out of Claude failover', async ({page}) => {
  await orchestrationFixture(page, false, {agent:'agy'});
  for (const mode of ['relay', 'failover']) {
    const form = await openOrchestration(page, mode);
    await form.getByLabel('Host', {exact:true}).selectOption('demo');
    const target = form.getByLabel('Exact managed session', {exact:true});
    await expect(target).toBeEnabled();
    await expect(target.locator('option[value=managed-exact]')).toHaveCount(mode === 'relay' ? 1 : 0);
  }
});

test('an unfamiliar saved agent remains visible without selecting a different agent', async ({page}) => {
  await startFixture(page, false);
  const form = await openStart(page);
  await chooseWorkspace(page);
  await page.evaluate(() => {
    const [key, draft] = Object.entries(localStorage).find(([key]) => key.startsWith('batc.start.'))!;
    localStorage.setItem(key, JSON.stringify({...JSON.parse(draft), agent:'future'}));
  });
  await page.reload();
  await expect(form.getByLabel('Agent', {exact:true})).toHaveValue('future');
  await expect(form.getByRole('button', {name:'Start session', exact:true})).toBeDisabled();
});

for (const locale of ['en-US', 'zh-TW']) test.describe(locale, () => {
  test.use({locale, viewport:{width:1280, height:800}});
  const zh = locale === 'zh-TW';
  test('Antigravity availability follows the host without changing the draft', async ({page}) => {
    const presets = [{id:'claude'}, {id:'codex'}];
    const state = await startFixture(page, false, {catalogs:{
      demo:[...presets, {id:'agy', available:true, start_modes:['worktree']}, {id:'grok', available:true}],
      other:[...presets, {id:'grok', available:false}],
    }});
    const form = await openStart(page);
    const agent = form.getByLabel(zh ? '代理' : 'Agent', {exact:true});
    const host = form.getByLabel(zh ? '主機' : 'Host', {exact:true});
    const workspace = form.getByLabel(zh ? '工作區' : 'Workspace', {exact:true});
    const submit = form.getByRole('button', {name:zh ? '開始工作階段' : 'Start session', exact:true});
    const preview = (label: string) => zh ? `${label}（試演模式）` : `${label} (preview)`;
    await expect(agent.locator('option')).toHaveText(['Claude','Codex',preview('Antigravity'),preview('Grok')]);
    await agent.selectOption('agy');
    await host.selectOption('other');
    await workspace.selectOption('other-ws');
    await expect(agent).toHaveValue('agy');
    await expect(agent.locator('option[value=agy]')).toHaveJSProperty('disabled', true);
    await expect(agent.locator('option[value=grok]')).toHaveJSProperty('disabled', true);
    // An availability note keeps the preview name.
    await expect(agent.locator('option[value=grok]')).toHaveText(`${preview('Grok')} · ${zh ? '找不到程式' : 'program not found'}`);
    await expect(submit).toBeDisabled();
    expect(state.posts).toHaveLength(0);
    await host.selectOption('');
    await expect(agent.locator('option[value=agy]')).toHaveJSProperty('disabled', false);
    await host.selectOption('demo');
    await workspace.selectOption('demo-ws');
    await expect(form.locator('.model-choice')).toContainText(zh ? '模型目錄尚不可用' : 'Model catalog unavailable');
    await expect(form.locator('datalist option')).toHaveCount(0);
    await submit.click();
    await expect(form).toContainText(zh ? '已確認啟動' : 'Start confirmed');
    expect(state.posts.map(post => post.body.params.agent)).toEqual(['agy']);
  });
});

test('a direct-only Antigravity preset is ineligible for a new worktree', async ({page}) => {
  await startFixture(page, false, {catalogs:{demo:[{id:'claude'}, {id:'agy', available:true, start_modes:['direct']},
    {id:'grok', available:true, stale:true}]}});
  const form = await openStart(page);
  await chooseWorkspace(page);
  const picker = form.getByLabel('Agent', {exact:true});
  await expect(picker.locator('option[value=agy]')).toHaveJSProperty('disabled', true);
  await expect(picker.locator('option[value=grok]')).toContainText('out of date');
});

test('a published checkout accepts direct Antigravity and excludes worktree-only Grok', async ({page}) => {
  const state = await publishedFixture(page, false, {
    extendCaps: caps => ({...caps, features:{...caps.features, host_preferences:{version:1}}}),
    extraDispatch: input => {
      const url = new URL(input.path, 'http://fixture');
      if (!url.pathname.endsWith('/preferences')) return;
      return {status:200, data:{version:1, host:'demo', model_preferences:{},
        model_catalog:{agent:url.searchParams.get('agent'), models:[], status:'unavailable'},
        agent_catalog:{status:'available', agents:[{id:'claude'}, {id:'agy', available:true, start_modes:['direct']},
          {id:'grok', available:true, start_modes:['worktree']}]}}};
    }
  });
  const form = await openPublished(page);
  const picker = form.getByLabel('Agent', {exact:true});
  await picker.selectOption('grok');
  await previewPublished(page);
  await expect(picker.locator('option[value=grok]')).toHaveJSProperty('disabled', true);
  await expect(form.locator('button.primary')).toBeDisabled();
  await picker.selectOption('agy');
  await form.locator('button.primary').click();
  await expect.poll(() => state.posts[0]?.body.params.agent).toBe('agy');
});
